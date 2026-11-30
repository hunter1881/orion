# Monitoring plan: does the model use the skills correctly?

**Why:** in the 2026-11-21 benchmark, both B-lite and Superpowers skipped their own process when the request did not ask for it. Turning rules into on-demand skills adds the same risk: a skill that is never invoked is a rule that is never applied.

## What is measured
| Signal | Source | Healthy |
|---|---|---|
| A risk-level skill is invoked before a worker is launched | `usage_log.py` → `process-monitor` (`NO-RISK-SKILL`) | every session with a worker |
| A reviewer is launched when a worker is launched | monitor (`NO-REVIEWER`) | every Medium or High session |
| Workers carry a `Task:` line | monitor (`NO-TASK-LINE`) plus the split gate | 100% (the gate blocks the rest) |
| Skills never invoked over a period | monitor, last line | none of risk-levels, orchestrate-stages or correction-round |
| Always-on token cost | `claude --plugin-dir <plugin> plugin details orion` | ~1.3k tokens plus ~0.5k of session-start text, vs ~8k of global rules today |
| Quality not lowered | a hidden acceptance test and `defects_after_approval` in the rounds log | equal to or better than global rules |

Run: `python -I <plugin>/skills/process-monitor/scripts/monitor.py --project <name>`, or ask for the `orion:process-monitor` skill.

## Trial protocol
1. Install the plugin in one repo at project scope (see README).
2. Avoid double loading: if the same rules also exist as user-level rules on that machine, disable one copy during the trial.
3. Compare runs with and without the plugin on the same task with a hidden acceptance test: time, tokens and quality.
4. Review the monitor output after each run. Any flag is a finding: fix the description, the preload or the session-start text, then run again.

## Better or more efficient ways to evaluate (open questions)
- **Session-start text vs CLAUDE.md:** the docs say static instructions belong in CLAUDE.md. A plugin cannot ship one, but the install could add a 5-line pointer to the project's CLAUDE.md. Compare whether that is followed better.
- **Skill descriptions as triggers:** sharpen the descriptions of the skills that are never invoked, and measure again.
- **Preloading vs on-demand:** preloading risk-levels into the agents costs ~2.3k tokens per launch. If the orchestrator already passes the level in the brief, it may be redundant. Measure.
- **Gates instead of reminders:** every rule that was skipped twice should become a hook (as the task-split gate did).
- **A UserPromptSubmit hook** that classifies the request ("does it touch product code?") and adds a one-line reminder only then. It could cost fewer tokens than the always-on text.
- **Hybrid execution** (small Sonnet workers and one final Opus reviewer) is not in the plugin yet. Its benchmark was stopped by the user and is still to be measured.

## Background check (2026-11-24)
`hooks/background_check.py` (SessionStart, SubagentStop, and PostToolUse on Agent|Task) lists wait loops (until/while/for ... sleep), whole-disk searches (`find /`, `grep -r` or `rg` on a drive root, `Get-ChildItem -Recurse` on a drive root, `dir /s`) and python runs started through a shell, older than `orphan_age_s` (default 3600 s, `.claude/orion.json`), that descend from the Claude Code process running the hook, and orphans of any session (parent process gone: wait loops, whole-disk searches and generic python/node/pytest/`dotnet test`/npx/stryker runs; editors, language servers, MCP servers and dev servers are skipped). Each entry gives its kind, PID, start time, age, command line and the exact stop command to run by hand (at most 5 entries plus a "+N more" line). Other sessions' live processes are never listed, and without the own session process only orphans are listed. It reads the current user's process table (~0.1 s; on Windows a process is read only when its owner SID, from OpenProcessToken and TokenUser, equals the current user's, and a process whose owner cannot be verified is skipped, with only its creation time kept for ancestry) and never stops anything. Threat table: command lines are other processes' text, so secret-looking values (key, token, secret, passw, auth, bearer, credential markers, URL user info and query values) are hidden, the text is flattened, cut to 200 characters and labelled as data; a failed scan prints nothing and exits 0; the hook has no kill call (a test checks the source and the calls).

### Redaction (2026-11-28)
Secret values are hidden by whole shell words, not by regex guesses of where a value ends (three regex rounds each leaked a new form). The text is split into words four times, once per dialect: Windows C runtime argv (double quotes only, a backslash escapes a backslash or a quote, a doubled quote is literal; https://learn.microsoft.com/en-us/cpp/c-language/parsing-c-command-line-arguments), POSIX sh (single quotes verbatim, backslash escapes elsewhere; https://docs.python.org/3/library/shlex.html), PowerShell (backtick escape, single quotes verbatim, doubled quotes literal; https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.core/about/about_quoting_rules) and a lenient reading (both quotes, a backslash escapes everywhere). A character is shown only when no reading puts it inside a secret, so a wrong reading can only hide more. Per word: after `name=` or `name:` the rest of the word is hidden; after a secret name in space form, the whole next word; after a secret name followed by a space inside a quoted argument (a nested `bash -c` or `pwsh -c` command), the rest of that argument; after `mysql`/`mariadb`, the rest of a `-p<value>` word.

Known limits (over-hiding is accepted, under-hiding is not):
- POSIX `ps -o args=` shows argv joined by spaces with its quotes dropped, so `--pass "a b"` arrives as `--pass a b`: only `a` is known to be the value and `b` is shown. Windows command lines keep their quotes.
- A secret that holds an unmatched quote, a backtick or a backslash before a quote makes some reading run to the end of its word or of the line, so later arguments can be hidden too.
- A secret name followed by a space inside a quoted argument hides the rest of that argument, readable arguments included.
- Secret names matched as a whole name (2026-11-30, audit M4): `passphrase`, `passin`, `passout`, `jwt`, `cookie`, `signature`, `session-id` after any prefix; `pass`, `pw`, `pin`, `otp`, `sid`, `sas`, `sig`, `psk`, `session`, `salt`, `seed`, `private`, `license` only as an option (`--pin`), a compound (`DB_PIN`, `--pfx-pass`) or followed at once by `=` or `:` (`pass:x`). Words that merely contain them (`--passthrough`, `bypass`, `ping`, `sessions.py`) and a bare word (`echo pass`) stay readable. A bracket or `)` may sit between a name and its `=`; after `sshpass`, `-p VALUE` and `-pVALUE` are hidden.
- Program-specific options (2026-11-30, audit round 2): an option is a secret only after its own program, never globally. `sshpass -p`, `redis-cli -a`, `docker login -p`, `curl -u|--user|--proxy-user` hide the next word (and `-pVALUE` / `-uVALUE` where the program allows the glued form); `mysql`/`mysqldump`/`mariadb` hide `-pVALUE` only (`mysql -p db` is a prompt plus a database name, so `db` stays readable; `-P` is the port). Any program: `--user`, `--basic` or `--proxy-user` followed by a `name:secret` word hides that word. `net use [device] UNC-path PASSWORD` hides the word after the UNC path unless it is a `/switch`. `docker run -p 8080:80`, `redis-cli -p 6379`, `ssh -p 22` and `ls -a` are untouched.
- Token shapes (the whole run up to a blank or quote is hidden; not preceded by a word character or dash): `ghp_ gho_ ghu_ ghs_ ghr_` + 8 or more characters, `github_pat_`, `glpat-`, `xox[abprs]-`, `sk-` + 16 or more, `AKIA`/`ASIA` + 12 or more capitals and digits. URL user info (`https://me:x@host`) was already hidden. In a URL on a host starting `hooks.`, or with `/hooks/`, `/webhook(s)/` or `/services/` in its path, every path segment of 12 or more word characters is hidden.
- Not covered (under-hiding, accepted for now): `cmd /c set NAME=a b&& ...` (cmd's `set` takes the rest of the line, so `b` is shown), and credentials without a secret name or a known program: `tool -pVALUE` of an unknown program, a token with an unknown prefix, a webhook secret shorter than 12 characters. Over-hiding: a `docker login` option rule covers the rest of the line, so a later `docker run -p x` in the same command line is hidden too.
