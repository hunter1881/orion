# Rounds log: writer hook and `orion-round`

## Flow
```
foreground:  Agent ──► SubagentStop (no pending launch: skip) ──► PostToolUse status=completed ──► append row
background:  Agent ──► PostToolUse status=async_launched ──► pending file (model, type)
                                     ... agent runs ...
             SubagentStop (pending launch found) ──► append row from transcript ──► delete pending file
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

## Threat table
Assets: the rounds log rows already written (append-only history), and any file outside the project.

| Input | Who controls it | Worst value tested | Threat (STRIDE) | Defense | Result (asset intact) |
|---|---|---|---|---|---|
| `rounds_log` in `.claude/orion.json` | User, agent, or a cloned repo | `../outside.csv`, `..\outside.csv`, `C:/outside.csv`, `/outside.csv`, `\\?\C:\…`, `\\localhost\C$\…`, `ROUNDS.csv:stream.csv` (ADS), `docs/../../x.csv`, `ROUNDS~1.csv` (8.3), `logs./r.csv`, `rounds.txt`, `NUL.csv`, `CON.csv`, `docs/AUX.csv`, `COM1.csv`, `lpt9.csv`, `conin$.csv`, `nul.x.csv`, `""`, `7` | Tampering (append outside the project, or a stray device-named file) | Allow-list: relative, segments `[A-Za-z0-9_][A-Za-z0-9._ -]*`, no `..`, `:`, trailing dot or space, no Windows device name, `.csv` suffix; then `realpath` containment; invalid setting = no write (no fallback), and the reminder says so | Existing `ROUNDS.csv` byte-identical, no other file created (`test_unsafe_configured_path_writes_nothing`, `test_windows_device_names_are_refused`, `test_reminder_reports_a_setting_the_writer_refuses`) |
| Log location through a link | Anyone who can create a junction or symlink in the project | `docs` junction to an outside folder; `docs` junction inside the project; file symlink inside the project | Tampering | `realpath` must stay under `realpath(project)`; the canonical path is used for the lock and the write | Outside file same sha256; one lock for both writers; link kept (`test_link_out_of_the_project_writes_nothing`, `test_hook_and_cli_share_one_lock_through_a_junction`, `test_cli_through_a_symlinked_log_*`, skipped without symlink privilege) |
| The log file itself | Same | Hard link to an outside file; a folder named `ROUNDS.csv` | Tampering | Refuse `st_nlink > 1` and non-regular files | Unchanged (`test_hardlinked_log_is_left_alone`, `test_cli_log_that_is_a_folder_is_refused`) |
| Existing rows | Hook and CLI racing; hand-written rows | 14 concurrent hooks (4 with the same id); 6 hooks racing 6 CLI rewrites; stray quotes `5" screen` / `7" screen` around the updated row; an unterminated quote; `"q"x`; old CRLF header without a final newline; extra cells; header without `agent` or without the CLI's column | Denial of service (lost, merged or shifted rows), Repudiation (duplicates) | Lock file `O_CREAT|O_EXCL` (10 s wait, 30 s stale) for hook and CLI; dedupe by `agent` under the lock; single `O_APPEND` write + fsync; csv-exact record spans; strict CSV or no write; the CLI re-reads its new text and refuses if the records change; temp file + `os.replace` (retried up to 2 s on a brief Windows handle) | Header once, each id once, no row lost, other records byte-identical (`test_concurrent_*`, `test_cli_and_hooks_race_*`, `test_lock_is_exclusive`, `test_cli_stray_quotes_keep_the_other_rows`, `test_broken_quotes_refuse_cli_and_hook`, `test_rows_follow_*`, `test_cli_keeps_cells_beyond_the_header`, `test_cli_last_row_without_final_newline_*`, `test_cli_missing_column_is_refused`) |
| Log open in another program | User (Excel) | A handle without sharing | Denial of service | The CLI exits 1: "close the file in Excel or another program and rerun"; the hook skips silently (the reminder lists the round) | Unchanged, no temp or lock left (`test_cli_log_open_in_another_program_says_how_to_fix`) |
| Hook stdin JSON | Claude Code (values partly from the model) | Empty, not JSON, a list, missing fields; `agentId` `../../evil`, `a\nb`, 65 chars with a tracked type; `resolvedModel` `=cmd|x`; `totalDurationMs` −5, `totalToolUseCount` true, `totalTokens` "9"; status `remote_launched`, unknown, null | Tampering (pending file outside its folder, CSV formula), Denial of service | Agent id allow-list before any path or row; model allow-list; numbers must be non-negative and not bool; only `completed` and `async_launched` act; every error swallowed, exit 0, no output | No log, no pending file, empty cells (`test_bad_input_*`, `test_malformed_agent_id_*`, `test_unsafe_model_*`, `test_negative_boolean_*`, `test_other_statuses_write_nothing`) |
| `agent_transcript_path` | Claude Code | Another agent's transcript; a missing one; an invalid UTF-8 byte | Information disclosure (wrong numbers), Denial of service (lost row) | Read only `agent-<id>.jsonl`; `errors='replace'`; unreadable = row with empty fields, pending removed | `test_stop_reads_only_its_own_transcript`, `test_background_missing_transcript_*`, `test_background_transcript_with_a_bad_byte_*` |
| Pending launch files | Hook (HOME) | A planted pending file for an untracked type | Tampering | Type checked again at stop against the current settings | No row (`test_stop_of_an_untracked_type_writes_nothing`) |
| CLI arguments | Orchestrator (may paste external text) | `=HYPERLINK(..)`, ideographic space + `=`, zero-width space + `=`, full-width `＝`, `−1`, U+2028, newline, 501 chars, Arabic-Indic and full-width digits, unknown id, `../x`, `1.5`, `-1`, `critical`, `--verd` | Tampering (formula injection, broken rows) | Fixed sets; counts and mutants with ASCII 0-9 only; text: one line, no control or invisible characters (Cc, Cf, Zl, Zp, Cs, Co, Cn), ≤ 500 chars, not starting with a formula sign or a look-alike; no abbreviations; unknown id refused | Byte-identical after every rejection (`test_cli_validates_values`, `test_cli_accepts_only_ascii_digits`, `test_cli_refuses_formula_and_invisible_variants`, `test_cli_rejects_*`) |
| `CLAUDE_PROJECT_DIR`, current folder | Claude Code, user | The CLI run without the variable | Tampering (wrong log) | Same resolver as the hook; the CLI never creates a log | `test_cli_uses_configured_log_and_cwd`, `test_cli_without_log_explains` |
| `PYTHONPATH`, current folder | Environment | A planted module in the current folder | Elevation of privilege | `python -I` everywhere; scripts add only their own plugin folder to `sys.path` | By construction |

## Accepted risks
Out of scope (deliberate local tampering or timing), or covered by the SessionStart reminder:
- A lock older than 30 s is broken, so a process paused that long could race. A fresh orphan lock (a killed hook)
  blocks writes for up to 30 s; that round gets no row and the reminder lists it.
- A background agent whose `SubagentStop` arrives before its launch `PostToolUse` gets no row (the reminder lists it).
- **Frozen row:** a background agent that stops more than once (resumed, or kept running by another SubagentStop
  hook) keeps the numbers of its first stop; later stops do not update the row.
- A path swapped for a link between the check and the write.
- `remote_launched` agents (cloud sessions) are not logged.
- `tokens` is the final request's context, not the run's total; the total is available from the OpenTelemetry token
  counters filtered to `query_source` "subagent" (same docs page).
