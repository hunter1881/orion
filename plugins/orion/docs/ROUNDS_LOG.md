# Rounds log: writer hook and `orion-round`

## Flow
```
foreground:  Agent ──► SubagentStop (no pending launch: skip) ──► PostToolUse status=completed ──► append row
background:  Agent ──► PostToolUse status=async_launched ──► pending file (model, type)
                                     ... agent runs ...
             SubagentStop (pending launch found) ──► append row from transcript ──► delete pending file
run start:   SubagentStart (spawn or resume) ──► state file with the start time (orion-rounds-runs/<agent-id>.json)
workflow:    agent() in a workflow script ──► SubagentStop (transcript under subagents/workflows/wf_<id>/) ──► append row
resumed:     SendMessage ──► agent runs again ──► SubagentStop (no pending, row exists):
               last row open (no judgment field set) ──► UPDATE it in place (add this run's minutes)
               last row closed (any judgment field set) ──► APPEND a new row: this run's tokens, minutes and tool uses only
cloud:       Agent ──► PostToolUse status=remote_launched ──► not logged (no local transcript or stop event)
orchestrator: orion-round <agent-id> --stage .. --verdict ..   (judgment fields only; each option replaces its field)
```
- Native fields (checked 2026-11-21, https://code.claude.com/docs/en/hooks, sections "Agent" and "SubagentStop";
  https://code.claude.com/docs/en/agent-sdk/typescript for `remote_launched`): PostToolUse `tool_response` has
  `status` (`completed` | `async_launched` | `remote_launched`), `agentId`, `resolvedModel`, `totalTokens`,
  `totalDurationMs`, `totalToolUseCount`. SubagentStop has `agent_id`, `agent_type`, `agent_transcript_path`.
- `tokens` = the context of the final request (input + cache read + cache creation + output), the definition of
  `totalTokens`, kept for continuity with earlier rows. Foreground: `totalTokens`. Background: the last request's
  `usage` in the transcript. Unknown = empty, never estimated.
- Pending launches live in `~/.claude/state/orion-rounds-pending/<agent-id>.json` (outside the repo).
- Records are split exactly as `csv.reader(strict=True)` reads them (a quote inside an unquoted field, `5" screen`,
  is text). A log that is not valid CSV is never appended to or rewritten; the CLI also refuses to write if the new
  text would not read back as the same records.
- The log path is canonical (`realpath`) after the checks, so the hook and the CLI share one lock file and a rewrite
  through a symlink updates its target.

## Resumed agents: one row per round, active minutes per run
- **Root cause of the frozen row** (real case: a worker ran ~2 h 16 min and passed ~520k tokens after a correction
  round by SendMessage, the log kept 248k at 32 min): the hook wrote the row at the agent's first stop and deleted
  the pending launch; every later SubagentStop of the same agent found no pending file and was treated as a
  foreground run ("PostToolUse writes that row"), and the writer also skipped any agent id that already had a row.
  A resumed agent does not fire a new Agent PostToolUse, so nothing ever updated the row.
- **Decision: one row per round, not one per agent id.** `orchestrate-stages` defines the log as "one row per worker
  or reviewer round" and decides from those rows when rounds stop (skill orchestrate-stages); `orion-round` replaces the judgment fields it is
  given. An earlier version of this hook updated a resumed agent's single row in place; that let `orion-round --round
  1` overwrite the round-0 verdict, blocking and major counts of the same agent (judgment history lost).
  - A stop of an agent whose **last row has any judgment field set** (`stage`, `round`, `level`, `verdict`, `blocking`, `major`, `minor`, `red_green`, `defects_after_approval`, `note` or `mutants`: the orchestrator closed or labeled that round) appends a NEW row with
    only that run's `tokens` (the context at the stop), `duration_min` (its active minutes) and `tool_uses` (the
    transcript total minus what the agent's earlier rows hold); `model` and `role` come from the earlier row, the
    judgment cells stay empty, and the closed row is never touched. A stop with no run start and no new tool uses
    (the same run reported twice) adds nothing.
  - A stop of an agent whose last row has **no judgment field** (still open) updates that row in place: latest `tokens`, the
    run's minutes added, `tool_uses` raised to the new total; `model` and `role` only if empty.
  - A `completed` result (foreground, native numbers) follows the same open/closed rule.
  - `orion-round <id>` changes the agent's **last** row, with these rules:
    - Judgment fields written to an open last row must carry both `--round` and `--verdict` (that closes it, so the
      next run starts a new row); otherwise exit 1, nothing written, the message shows the command.
    - `--round N` selects the row that holds round N when exactly one does. If none does and the last row has no
      round, it labels the last row; if the last row holds another round it exits 1 and says which (a wrong label is
      fixed by hand in the CSV cell). Two rows with the same round for one agent are refused ("delete the duplicate
      row by hand").
    - `--defects-after-approval N` (or `--set-defects`), with an optional `--note`, goes to the agent's last row that
      has a verdict, even when a later open row exists; with no such row it exits 1.
    - `--role` is not a judgment field and can be set on an open row.
  - The update is an atomic rewrite (temp file + `os.replace`) under the same lock as the CLI; every other record
    stays byte-identical, and nothing is written if the new text would not read back as the same records.
- **Active minutes (R2).** The transcript's first-to-last timestamp counts every idle gap between a stop and a resume
  (one real agent logged 25.3 min against ~4.2 min of work). The hooks docs say SubagentStart "runs when Claude spawns
  a subagent with the Agent tool, when Claude resumes a subagent, and each time an in-process agent team teammate
  handles a new message" (checked 2026-11-24, https://code.claude.com/docs/en/hooks). So SubagentStart stores the
  start time under `~/.claude/state/orion-rounds-runs/<agent-id>.json` (tracked types only, id allow-list) and the
  stop adds (stop - start) for that run and deletes the file. If the start was not recorded (the hook was installed
  mid-run, or the file is unreadable): the first row of an agent falls back to the transcript span (one run, no idle
  gap to speak of); a later run leaves minutes unchanged (open row) or empty (new row). It is never estimated.
  Relied on: SubagentStart firing on resume (documented, not observed live), and the hook's own clock at the stop.

## Context alarm
- A hand-back whose `tokens` pass `context_alarm_tokens` (`.claude/orion.json`, positive whole number, default
  250000; anything else falls back to the default) makes the hook tell the orchestrator the agent id, its tokens and
  the fix: stop it at a clean point, give the rest and any correction round to a fresh agent.
- Documented channel (https://code.claude.com/docs/en/hooks, checked 2026-11-24): PostToolUse
  `hookSpecificOutput.additionalContext` ("The `additionalContext` field passes a string from your hook into Claude's
  context window. Claude Code wraps the string in a system reminder and inserts it into the conversation at the point
  where the hook fired."); it blocks nothing and the hook exits 0. SubagentStop cannot reach the orchestrator: "To
  inject context into the parent session after a subagent returns, use a PostToolUse hook on the Agent tool
  instead." (its `additionalContext` and `decision: block` keep the subagent running).
- Foreground: the `completed` PostToolUse has `totalTokens`, so the alarm is printed right there.
- Background or resumed: the PostToolUse only fired at launch (no usage fields), so the SubagentStop that sees the
  tokens stores the alarm in `~/.claude/state/orion-context-alarms/<session>.<agent>.json`; the next Agent|Task or
  SendMessage PostToolUse of the same session prints it once and deletes it. Files older than 7 days are dropped.
- SendMessage (how a correction round resumes a worker): the rounds_log PostToolUse matcher is `Agent|Task|SendMessage`.
  Checked 2026-11-24: the tools reference names the tool `SendMessage` ("the tool names are the exact strings you use
  ... in hook matchers") and the hooks page says PreToolUse and PostToolUse run "on every tool call inside the
  agentic loop, except EndConversation calls". For SendMessage the hook only delivers queued alarms; it never writes
  a row, whatever the response holds (the row follows the agent's stops).
- Limit: the alarm appears at the orchestrator's next Agent, Task or SendMessage call, not at the instant of the stop.

## Threat table
Assets: the rounds log rows already written (history; the hook only appends rows or updates the measured cells of one row), and any file outside the project.

| Input | Who controls it | Worst value tested | Threat (STRIDE) | Defense | Result (asset intact) |
|---|---|---|---|---|---|
| `rounds_log` in `.claude/orion.json` | User, agent, or a cloned repo | `../outside.csv`, `..\outside.csv`, `C:/outside.csv`, `/outside.csv`, `\\?\C:\…`, `\\localhost\C$\…`, `ROUNDS.csv:stream.csv` (ADS), `docs/../../x.csv`, `ROUNDS~1.csv` (8.3), `logs./r.csv`, `rounds.txt`, `NUL.csv`, `CON.csv`, `docs/AUX.csv`, `COM1.csv`, `lpt9.csv`, `conin$.csv`, `nul.x.csv`, `""`, `7` | Tampering (append outside the project, or a stray device-named file) | Allow-list: relative, segments `[A-Za-z0-9_][A-Za-z0-9._ -]*`, no `..`, `:`, trailing dot or space, no Windows device name, `.csv` suffix; then `realpath` containment; invalid setting = no write (no fallback), and the reminder says so | Existing `ROUNDS.csv` byte-identical, no other file created (`test_unsafe_configured_path_writes_nothing`, `test_windows_device_names_are_refused`, `test_reminder_reports_a_setting_the_writer_refuses`) |
| Log location through a link | Anyone who can create a junction or symlink in the project | `docs` junction to an outside folder; `docs` junction inside the project; file symlink inside the project | Tampering | `realpath` must stay under `realpath(project)`; the canonical path is used for the lock and the write | Outside file same sha256; one lock for both writers; link kept (`test_link_out_of_the_project_writes_nothing`, `test_hook_and_cli_share_one_lock_through_a_junction`, `test_cli_through_a_symlinked_log_*`, skipped without symlink privilege) |
| The log file itself | Same | Hard link to an outside file; a folder named `ROUNDS.csv` | Tampering | Refuse `st_nlink > 1` and non-regular files | Unchanged (`test_hardlinked_log_is_left_alone`, `test_cli_log_that_is_a_folder_is_refused`) |
| Existing rows | Hook and CLI racing; hand-written rows | 14 concurrent hooks (4 with the same id); 6 hooks racing 6 CLI rewrites; stray quotes `5" screen` / `7" screen` around the updated row; an unterminated quote; `"q"x`; old CRLF header without a final newline; extra cells; header without `agent` or without the CLI's column | Denial of service (lost, merged or shifted rows), Repudiation (duplicates) | Lock file `O_CREAT|O_EXCL` (10 s wait, 30 s stale) for hook and CLI; dedupe by `agent` under the lock; single `O_APPEND` write + fsync; csv-exact record spans; strict CSV or no write; the CLI re-reads its new text and refuses if the records change; temp file + `os.replace` (retried up to 2 s on a brief Windows handle; one implementation, in `rounds_log.py`, used by the hook and `orion-round`) | Header once, each id once, no row lost, other records byte-identical (`test_concurrent_*`, `test_cli_and_hooks_race_*`, `test_lock_is_exclusive`, `test_cli_stray_quotes_keep_the_other_rows`, `test_broken_quotes_refuse_cli_and_hook`, `test_rows_follow_*`, `test_cli_keeps_cells_beyond_the_header`, `test_cli_last_row_without_final_newline_*`, `test_cli_missing_column_is_refused`) |
| Log open in another program | User (Excel) | A handle without sharing | Denial of service | The CLI exits 1: "close the file in Excel or another program and rerun"; the hook skips silently (the reminder lists the round) | Unchanged, no temp or lock left (`test_cli_log_open_in_another_program_says_how_to_fix`) |
| Hook stdin JSON | Claude Code (values partly from the model) | Empty, not JSON, a list, missing fields; `agentId` `../../evil`, `a\nb`, 65 chars with a tracked type; `resolvedModel` `=cmd|x`; `totalDurationMs` −5, `totalToolUseCount` true, `totalTokens` "9"; status `remote_launched`, unknown, null | Tampering (pending file outside its folder, CSV formula), Denial of service | Agent id allow-list before any path or row; model allow-list; numbers must be non-negative and not bool; only `completed` and `async_launched` act; every error swallowed, exit 0, no output | No log, no pending file, empty cells (`test_bad_input_*`, `test_malformed_agent_id_*`, `test_unsafe_model_*`, `test_negative_boolean_*`, `test_other_statuses_write_nothing`) |
| `agent_transcript_path` | Claude Code | Another agent's transcript; a missing one; an invalid UTF-8 byte | Information disclosure (wrong numbers), Denial of service (lost row) | Read only `agent-<id>.jsonl`; `errors='replace'`; unreadable = row with empty fields, pending removed | `test_stop_reads_only_its_own_transcript`, `test_background_missing_transcript_*`, `test_background_transcript_with_a_bad_byte_*` |
| Run start state `orion-rounds-runs/<id>.json` | Hook (HOME) | `../../evil`, 65-char id, untracked type `Explore`, a start file with a bool or text `start`, a stop with no start | Tampering (file outside the folder), wrong minutes | Id allow-list and tracked type before any path; `start` must be a finite number else ignored; file consumed at the stop | No file outside the folder, minutes empty or unchanged (`test_subagent_start_records_only_tracked_agents_with_safe_ids`, `test_foreground_stop_clears_the_run_start_and_writes_nothing`) |
| Closed rounds (rows with any judgment field set) | Orchestrator via `orion-round`; the hook at a later stop | Reject in round 0, resume, approve in round 1 on one id; the same stop reported 3 times; a stop with no start; a `completed` result after a closed row; a round-0 row labeled but not yet judged, resumed, then `--round 1`; two rows with the same round | Tampering (round-0 verdict, blocking, major overwritten), Repudiation (duplicate rows) | A closed row is never rewritten: a new run appends a new row with that run's numbers only; open rows update in place; `--round N` picks the row holding N, ambiguity or a different round on the last row is refused | Round-0 record byte-identical; two rows, not three (`test_resumed_run_after_a_closed_round_*`, `test_orion_round_picks_the_row_*`, `test_orion_round_refuses_an_ambiguous_round_*`, `test_a_round_label_without_a_verdict_*`, `test_orion_round_refuses_a_different_round_*`, `test_a_repeated_stop_*`, `test_a_completed_result_after_a_closed_round_*`) |
| Resumed-agent update (open rows) | Hook racing the CLI and other hooks; a stop of another type | 5 stops updating one row while 5 CLI writes and 5 other hooks run; CRLF log with no final newline; `5" screen` rows around it; stop with an untracked type; stop with no row | Tampering (judgment fields overwritten, rows lost), Denial of service | Only `tokens`, `duration_min`, `tool_uses` (and empty `model`/`role`) change, filtered by the file's own header; minutes are added per run, tool uses never go down; same lock; temp file + `os.replace`; records re-split and compared before the write; type re-checked at every stop | Judgment cells, other records and line endings byte-identical, one row per id (`test_resumed_*`, `test_update_*`, `test_updates_of_one_row_race_*`, `test_stop_update_of_an_untracked_type_changes_nothing`) |
| `context_alarm_tokens` | User, agent, or a cloned repo | `"big"`, `-5`, `0`, `true`, `1.5`, `null` | Denial of service (alarm noise or silence) | Positive whole number or the 250000 default; never blocks | Default used (`test_threshold_comes_from_orion_json_and_bad_values_fall_back`) |
| `session_id` of the payload (alarm file name) | Claude Code | `../../evil` | Tampering (file outside the alarm folder) | Same allow-list as agent ids before it becomes part of a name; no match = no alarm file | No file outside `orion-context-alarms` (`test_unsafe_session_id_never_reaches_a_path`) |
| Alarm files | Hook (HOME) | An alarm of another session; an old one | Information disclosure (wrong session sees it) | File name starts with the session id and a dot; delivered once and deleted; dropped after 7 days | Other session sees nothing (`test_background_alarm_is_delivered_once_*`) |
| Pending launch files | Hook (HOME) | A planted pending file for an untracked type | Tampering | Type checked again at stop against the current settings | No row (`test_stop_of_an_untracked_type_writes_nothing`) |
| CLI arguments | Orchestrator (may paste external text) | `=HYPERLINK(..)`, ideographic space + `=`, zero-width space + `=`, full-width `＝`, `−1`, U+2028, newline, 501 chars, Arabic-Indic and full-width digits, unknown id, `../x`, `1.5`, `-1`, `critical`, `--verd` | Tampering (formula injection, broken rows) | Fixed sets; counts and mutants with ASCII 0-9 only; text: one line, no control or invisible characters (Cc, Cf, Zl, Zp, Cs, Co, Cn), ≤ 500 chars, not starting with a formula sign or a look-alike; no abbreviations; unknown id refused | Byte-identical after every rejection (`test_cli_validates_values`, `test_cli_accepts_only_ascii_digits`, `test_cli_refuses_formula_and_invisible_variants`, `test_cli_rejects_*`) |
| `CLAUDE_PROJECT_DIR`, current folder | Claude Code, user | The CLI run without the variable | Tampering (wrong log) | Same resolver as the hook; the CLI never creates a log | `test_cli_uses_configured_log_and_cwd`, `test_cli_without_log_explains` |
| `PYTHONPATH`, current folder | Environment | A planted module in the current folder | Elevation of privilege | `python -I` everywhere; scripts add only their own plugin folder to `sys.path` | By construction |

## Accepted risks
Out of scope (deliberate local tampering or timing), or covered by the SessionStart reminder:
- A lock older than 30 s is broken, so a process paused that long could race. A fresh orphan lock (a killed hook)
  blocks writes for up to 30 s; that round gets no row and the reminder lists it.
- A background agent whose `SubagentStop` arrives before its launch `PostToolUse` gets no row (the reminder lists it).
- **Update lost while the log is open elsewhere:** if Excel (or another program) holds the log, the in-place update
  fails and is skipped silently; the row keeps its earlier numbers until a later stop succeeds. A new row is still a
  plain append and is not affected.
- **Late background alarm:** it is shown at the next Agent, Task or SendMessage PostToolUse of the session, not at
  the stop itself; an orchestrator that makes none of those calls sees it only through the rounds log.
- A path swapped for a link between the check and the write.
- `remote_launched` agents (cloud sessions) are not logged.
- `tokens` is the final request's context, not the run's total; the total is available from the OpenTelemetry token
  counters filtered to `query_source` "subagent" (same docs page).
