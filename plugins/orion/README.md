# orion (trial)

A Claude Code plugin that packages a risk-based multi-agent development process:
- risk levels that decide how much review a change gets;
- a worker and an independent reviewer;
- correction-round locks (snapshot, red-green, sealed attacks, test-change control);
- a brief and task-splitting gate, a write gate for read-only agents, a research source gate and a heavy-run gate;
- process monitoring.

It replaces about 8k tokens of always-loaded global rules with about 1.7k tokens: skill descriptions plus a short session-start text. The detail loads only when used.

## Contents
- `skills/` holds 16 skills: risk-levels, subagent-models, agent-efficiency, multi-agent-orchestration, software-quality, simplicity, security, accessibility, orchestrate-stages, correction-round, threat-analysis, agent-cost-audit, process-monitor, research, clarify-plan and qa.
- `agents/` holds 4 agents: the `software-engineer` worker, the `architecture-reviewer` reviewer, the `researcher` and the `qa-engineer` (the last two run only when asked).
- `hooks/` holds these hooks:
  - session start (the core facts);
  - brief and split gate (worker and reviewer briefs need `Risk:` and `Tests:` lines, a worker brief also a `Task:` line, see below);
  - research source gate (asks before fetching a host outside the curated list, see below);
  - heavy-run gate (test runs go through `orion-run`, see below);
  - write gate (per agent: the reviewer writes only its memory, `.cache/` and `.tmp/`; the researcher only `.tmp/research/`; QA only `.tmp/qa/` and new spec files under test folders (never an existing file); it also works inside git worktrees; shell writes are not inspected);
  - usage log;
  - rounds log and its reminder;
  - background-task check;
  - machine recorder (opt-in, off by default, see below).

  Their tests are in `hooks/tests/`.
- `bin/` holds 3 commands, each with a `.cmd` shim for Windows: `orion-run` (heavy runs), `orion-round` (rounds log) and `orion-mutate` (mutation tests of the changed lines).
- `docs/WORKFLOW.md` shows the flow end to end, with diagrams.
- `docs/decisions/` holds the evidence behind the rules.
- `docs/MONITORING.md` explains how to check that the skills are actually used, and which alternatives to evaluate.
- `docs/ROUNDS_LOG.md` is the design and threat table of the rounds log.

## Install (one repo, project scope)
The repository's root `README.md` also covers the user-scope install, the first use, updating and removing.

From GitHub (while the repo is private, the machine must be logged in to GitHub with access to it):
```
claude plugin marketplace add <owner>/<repo> --scope project
claude plugin install orion@orion-marketplace --scope project
```
From a local clone:
```
claude plugin marketplace add <path-to-clone> --scope project
claude plugin install orion@orion-marketplace --scope project
```
Commit `.claude/settings.json` so the repo declares the plugin.

## Recommended MCP servers
Orion works without them, and each agent says what it misses and recommends installing them when it needs one.
- **context7** (library and framework documentation for the research step, skill `orion:research`): see its README for the install command.
- **Playwright MCP** (the `qa-engineer` agent; required for UI testing), with these options:
  - `--isolated`: each browser session starts clean, in memory, so a reproduced bug does not depend on an earlier session;
  - `--caps=storage`: lets QA load a saved test login (storage-state file) instead of typing credentials;
  - `--output-dir .tmp/qa`: screenshots and evidence stay in the project;
  - optional `--allowed-origins "<test origins>"`: a guard against slips, not a security boundary.
  ```
  claude mcp add -s user playwright -- npx @playwright/mcp@latest --isolated --caps=storage --output-dir .tmp/qa
  ```
  To verify on each machine; on Windows the command may need a `cmd /c` wrapper. An existing server without these options keeps working; QA reports what it misses.
- **Chrome DevTools MCP** (optional, performance and Lighthouse only).

## Check
```
claude plugin validate <path-to-clone>
claude --plugin-dir <path-to-clone>/plugins/orion plugin details orion
bin/orion-run -- <python> -m pytest hooks/tests skills -q
```
Run the tests from `plugins/orion/`. `<python>` is a Python 3.11 or newer with `pytest` installed (the plugin itself needs no packages; only its test suite needs pytest). A system Python usually lacks it: use a virtual environment (`python -m venv .venv`, then `.venv/Scripts/python -m pip install pytest` on Windows or `.venv/bin/python -m pip install pytest` elsewhere) and pass that interpreter. The run goes through `orion-run` because the heavy-run gate denies a bare test run; the full run takes about ten minutes, so start it in the background. There is no CI workflow in this repository; this command is the check.

## Requirements
- **Python:** the hooks need Python 3.9 or newer; the correction-round tools (`round_guard.py`, which reads TOML with `tomllib`) need 3.11 or newer and say so when started on an older one. `orion-mutate` has no 3.10+ syntax (checked by parsing it as 3.9, not by running it on 3.9); its Python engine uses 3.11 features when present. Python must be on PATH as `python` or `python3`. The launcher caches the interpreter it found (in the plugin data folder, else a per-user cache folder; nothing is cached when no per-user folder is known) and checks it again at every session start: a broken interpreter is replaced or the cache deleted, with the visible "gates are off" line; between two session starts a cached interpreter that breaks leaves the gates off. Hooks run through the launcher `hooks/run-hook.cmd` (a cmd/sh polyglot, so it works on Windows with or without Git Bash, and on macOS and Linux). The launcher takes the hook by name (`./run-hook.cmd <name>.py`, after a `cd` into the hooks folder), refuses anything that is not a plain `<name>.py` there, tries `python` then `python3`, skips any that does not run or is older than 3.9, and caches the interpreter path (`orion-hooks-python.txt` in `CLAUDE_PLUGIN_DATA`, else `LOCALAPPDATA` or `TEMP` on Windows, else `XDG_CACHE_HOME` or `~/.cache`); a cached interpreter that no longer exists is looked up again. Without a usable Python the hooks fail open, so **no gate blocks anything**; the SessionStart hook then prints one visible line saying so. A hook that fails to start never blocks a tool call (`onFailure: continue` on the PreToolUse hooks; needs Claude Code 2.1.295 or newer). **Known limit:** under Git Bash on Windows, a plugin folder whose path contains `(` or `&` makes the launcher fail to start (Git Bash passes the unquoted path to cmd.exe); the gates are then off for that install. Spaces and other characters work in Git Bash, pwsh and Windows PowerShell 5.1. Check with `python --version` in the shell Claude Code uses.
  **Why the hooks keep the shell form, not the exec form (`command` + `args`), tested 2026-11-27 on Windows with Node `spawn` and no shell:** the hooks docs say exec form needs a real executable (a `.cmd` fails, measured `EINVAL`); `sh` as the command is not on PATH without Git Bash (`ENOENT`); `cmd /c` exists only on Windows; `python` or `python3` as the command loses the launcher's python/python3 search and its cache (on that machine `python3` is a Store stub that exits 9009). Speed was not the issue (about 50 to 130 ms per call for every working form). Do not retry it unless the docs add a per-platform command.
- git, used by the correction-round tool.
- **Language-server plugins** for the languages of the repo. The agents rely on LSP lookups to read less (skill `orion:agent-efficiency`). Without them, LSP calls fail and agents fall back to reading whole files:
  ```
  claude plugin install pyright-lsp@claude-plugins-official --scope user
  claude plugin install typescript-lsp@claude-plugins-official --scope user
  claude plugin install csharp-lsp@claude-plugins-official --scope user
  ```
  Each plugin also needs its server binary on PATH: `pyright`, `typescript-language-server` or `csharp-ls`.

## Recommended settings (a plugin cannot set these)
- `"worktree": { "baseRef": "head" }` in settings makes agent worktrees (`isolation: "worktree"`) start from the current branch.

## Not part of this plugin, on purpose
**Commits, pushes and their permissions belong to each environment.** The plugin never blocks, gates or logs a commit or a push. If you want protections such as asking before `git push --force` or requiring a review trailer, configure them in that machine's or repo's own settings and hooks.

## Settings
All settings are optional: with no file, the defaults below apply. The plugin never creates or changes these files. There are two, each one JSON object:
- **User file**, `~/.claude/orion.json`: for the whole machine.
- **Project file**, `<project>/.claude/orion.json`: for that project only.

A setting counts only in the file named here.

| Setting | File | Default | What it does |
|---|---|---|---|
| `heavy_run_mode` | User; a project may only set `"serial"` | `"serial"` | `serial`: one test run at a time. `slots`: small runs share a CPU and RAM budget |
| `cpu_slots` | User | 75 % of the logical CPUs | CPU budget in `slots` mode |
| `ram_margin_gb` | User | `2` | Free RAM to keep in `slots` mode |
| `machine_recorder` | User | `false` | `true` records CPU, memory and disks once a minute |
| `heavy_run_gate` | Project | `true` | `false` lets test runs start without `orion-run` |
| `heavy_commands` | Project | none | Regexes of other heavy commands; they must use `orion-run` and run alone |
| `heavy_tests` | Project | none | Slow tests that only the orchestrator starts |
| `never_skip_tests` | Project | none | Test sets that always run in the full run (read by the orchestrator, not by a hook) |
| `rounds_log` | Project | `ROUNDS.csv`, or `docs/ROUNDS.csv` if only that one exists | Where the rounds log is: a relative `.csv` path inside the project |
| `rounds_tracked_agents` | Project | worker and reviewer | More subagent types to log |
| `context_alarm_tokens` | Project | `250000` | Context size at which a finished subagent raises a warning |
| `task_budget_min`, `task_budget_files` | Project | `15`, `5` | Estimate above which a «single» task gets a warning to split it |
| `orphan_age_s` | Project | `3600` (minimum 60) | Age in seconds at which a leftover background process is reported |
| `research_domains` | Project | none | More hosts that can be fetched without asking |
| `mutate_jobs` | Project | half the logical CPUs | Parallel jobs of `orion-mutate` |
| `mutate_max`, `mutants_per_line` | Project | `30`, `2` | Limits on the mutants of one run and of one line |
| `mutate_priority` | Project | `"low"` | CPU priority of `orion-mutate` |
| `mutate_workdir` | Project | system temp folder | Existing folder, outside the project, for the temporary copy of `orion-mutate` |

## Rounds log
- `rounds_log.py` (PostToolUse on Agent, SubagentStop) appends one row per finished worker or reviewer with the measured fields: date, role, model, agent id, tokens (the context of the final request, as `totalTokens`), minutes and tool uses. One row per round: a resumed agent whose row the orchestrator already labelled gets a new row for its next run, and the labelled row is never touched (`docs/ROUNDS_LOG.md`); writes go under a lock file.
- `orion-round <agent-id> --stage S --round N --level L --verdict V ...` (in `bin/`, with a `.cmd` shim for Windows) sets the judgment fields of that row; each option replaces its field. `orion-round --set-defects <agent-id> N` records defects found later. Run `orion-round --help` for all options.
- `orion-mutate --base <git ref>` (in `bin/`, with a `.cmd` shim) mutates only the lines changed since the ref, in a temp copy, and prints `mutants=N killed=K survived=S timeout=T seconds=X` plus one line per survivor, once per language. It picks the engine from the changed files: Python (built in); C# `.cs` with Stryker.NET (`dotnet stryker`); JavaScript and TypeScript (`.js .jsx .mjs .cjs .ts .tsx .vue`) with StrykerJS, Vitest verified (Karma and Angular are not supported: it says so and exits 2). A mixed change runs each engine; the exit code is the highest (0 finished, 1 red baseline, 2 invalid use or environment problem). The Stryker tools are never installed for you: when one is missing it exits 2 with the local install command (`dotnet new tool-manifest` + `dotnet tool install dotnet-stryker`, or `npm install --save-dev @stryker-mutator/core @stryker-mutator/vitest-runner`). In the Stryker engines `NoCoverage` counts as survived (marked `[no coverage]`), `Timeout` as killed, and `CompileError`, `RuntimeError` and `Ignored` are listed on a separate line, never as killed. They have no max-mutants option, so `--max-mutants` limits the changed lines passed (`ceil(max / per_line)` per language; a line can yield more mutants) and `--engine-timeout S` (default 1800) kills a run that hangs. Python details follow. Mutants run in parallel (`--jobs N`, default half the logical processors (threads); each job is one full copy of the project on disk, so use `--jobs 1` when the tests share state outside the copy: a fixed port, a file, a database, or their own time limits such as pytest-timeout; a mutant that times out under load is re-run alone before it counts) and a review is capped (`--max-mutants M`, default 30, spread by operator priority, file and line; the skipped count is printed); both can be set in `.claude/orion.json` as `mutate_jobs` and `mutate_max`. Test runs start at low CPU priority by default (`--priority low|normal` or `mutate_priority` in `.claude/orion.json`; the flag wins): BELOW_NORMAL through the Job Object and the creation flags on Windows (grandchildren included), `nice +10` once for the whole run on POSIX; on Python 3.11+ jobs use a process group instead of a new session, so on Linux they share one autogroup (one CPU share instead of one each), and nice only orders them inside it (before 3.11 each job is still its own session). Only CPU priority is lowered: disk I/O (every job is a full copy of the project) and memory are not covered, so keep `--jobs` modest. If the priority cannot be set, the run continues at normal priority and prints one note. Run `orion-mutate --help`. Before any test runs it checks that the tests import the copy, not the project. Accepted residuals, caught after one normal test run (exit 2, files named) but not prevented: a namespace package nothing can resolve, an import hook registered by the project's `conftest.py`, and a pytest plugin loaded through `-p` or `addopts`.
- `rounds_reminder.py` (SessionStart) lists finished rounds without a row and approvals not yet checked.
- Design and threat table: `docs/ROUNDS_LOG.md`.

Both read `ROUNDS.csv` or `docs/ROUNDS.csv` (the hook creates `ROUNDS.csv` when neither exists). Optional `.claude/orion.json`:
```json
{
  "rounds_log": "path/to/rounds.csv",
  "rounds_tracked_agents": ["my-extra-agent"]
}
```
- `rounds_log` sets another log location: a relative `.csv` path inside the project.
- `rounds_tracked_agents` adds subagent types to watch, besides the worker and the reviewer.
- `never_skip_tests` (a list of test paths or markers, read by the orchestrator, not by a hook) names the test sets that always run in the orchestrator's full run and that every brief names (skill `orion:risk-levels`, Which tests to run).
- `research_domains` (a list of host names, read by `research_source_gate.py`) adds hosts to the curated research sources of `skills/research/domains.txt`; a subdomain of a listed host counts too. A leading `*.` is stripped; entries that are not plain host names with a dot (`com`, `*`, a path) are ignored. List a site, never a shared suffix such as `co.uk` or `github.io`: every host under it would pass.
- `heavy_commands` (a list of regexes, read by `heavy_run_gate.py`) names the project's other heavy commands (renders, long scans) that must go through `orion-run`; `heavy_run_gate` (`false` turns that gate off).
- `heavy_tests` (a list of path fragments or test names, read by the brief gate of `split_task_gate.py` and by the heavy-run gate) names the slow or heavy tests that only the orchestrator starts. A worker or reviewer brief that names one, unless the sentence forbids it, is denied unless it carries a `Tests-override:` line.
- **Where the project file is found.** Hooks get `CLAUDE_PROJECT_DIR` from Claude Code. The commands you start in a shell (`orion-run`, `orion-round`) use it when set; otherwise they walk up from the current folder and take the nearest folder that holds `.claude/orion.json`, so a run started from `<project>/software` or from a git worktree subfolder applies the project's `heavy_commands`, `heavy_run_mode` and `rounds_log`. The user's own file `~/.claude/orion.json` (or `$ORION_RUN_HOME/.claude/orion.json`) is never taken as a project's file: the walk stops on reaching the home folder. The walk also stops at the first folder holding `.git` (a folder in a clone, a file in a worktree; that folder is still checked), so a checkout without its own file does not borrow the file of a repository around it. One exception: a git worktree with no file of its own (for example the file is git-ignored, so the worktree has no copy) uses the file of its main checkout, found by reading the worktree's `.git` file and its `commondir` (no git process; a submodule has no `commondir` and is not changed; a broken pointer means no file found; a main checkout that is the home folder is never used). The nearest file is chosen by existing, so a malformed one still shows its note. With no file found, the current folder is used, as before; that includes the home folder itself as the current folder, where the user's own file then applies (it can only make a run stricter). A lookup failure never stops a run, and a missing home variable only drops that home from the exclusions. Limits: a nested `.claude/orion.json`, a nested clone or a submodule is its own scope (the file above it is not merged in), and a link inside the project that points outside it is walked where it really lives. `orion-mutate` uses the git top-level folder and is unchanged.

### Heavy runs: `orion-run` and the heavy-run gate (blocks)
Several agents on one machine used to start test runs at the same time, at normal priority, and froze it; runs that died left browsers and workers behind.
- `orion-run [--label TEXT] [--wait-max MINUTES] [--cpu N] [--ram GB] [--exclusive] -- <command> [args...]` (in `bin/`, with a `.cmd` shim) runs, by default, one heavy command at a time per user and machine, across sessions and worktrees. It takes an OS file lock (`%LOCALAPPDATA%\orion\heavy-run.lock` on Windows, `$XDG_STATE_HOME/orion/` or `~/.local/state/orion/` elsewhere; never the temp folder, which differs per session; `ORION_HEAVY_LOCK` overrides it). A second run waits, prints who holds the lock once, and starts when it is free; past `--wait-max` (default 60) it exits 75. The command and every descendant run at below-normal CPU priority (Job Object on Windows, `nice +10` on POSIX), and when `orion-run` ends or is killed the whole tree ends with it (Windows Job Object kill-on-close; POSIX process group on SIGINT/SIGTERM; a SIGKILL of `orion-run` itself on POSIX can leave the tree running). It returns the command's exit code (127 when the command is not found). The lock is released by the OS when the holder dies, so it never goes stale. `orion-mutate` holds the same lock for its whole run. Argv only: it never passes the command through a shell. Accepted limits: the holder file keeps the first 200 characters of the command line in the user's profile; setting `ORION_HEAVY_LOCK_HELD` to the holder's pid skips the lock (nesting); `.cmd` targets go through cmd.exe.
- **Resource slots (opt-in, `heavy_run_mode`).** By default (`serial`) `orion-run` behaves as above. With `"heavy_run_mode": "slots"` in the user file `~/.claude/orion.json`, small runs share a CPU and RAM budget instead of queuing one by one: `cpu_slots` defaults to 75 % of this machine's logical processors (at least 1), derived at every run and never written to a file, so a synced config cannot carry another machine's number (a hand-written value is clamped to this machine); a run starts only when available RAM is at least its declared RAM plus `ram_margin_gb` (default 2; clamped to the total RAM). A project's `.claude/orion.json` can only tighten: `"heavy_run_mode": "serial"` there wins, `slots` or budget keys there are ignored. Weight per run: `pytest -n K` takes K slots (`-n` is read from the argv, `PYTEST_ADDOPTS` and the first ini file pytest would use), `pytest` without `-n` takes 1, a targeted vitest, jest, `dotnet test`, playwright, karma, `ng test` or `npm|pnpm|yarn test` takes half the budget, and a full suite, `-m slow`, a `heavy_commands` match or any other command runs exclusive (alone); `--cpu N`, `--ram GB` and `--exclusive` override it. Every shared pytest run gets `PYTEST_XDIST_AUTO_NUM_WORKERS` capped at its slots. Waiters are served first in, first out (a later run may start only if the first in line still fits), and serial-mode runs and `orion-mutate` queue in the same line, so a stream of small runs cannot starve them. Old and new versions of `orion-run` never overlap (the lock file is shared by small runs and exclusive for the rest). Each run appends one line to `~/.claude/state/orion-run.jsonl` (label, mode, slots, RAM, reason, wait and run seconds, exit code, `cpu_s` and `key`) so the budget can be tuned from data. `cpu_s` is the whole tree's user plus kernel CPU seconds, or `null` when it cannot be measured (never 0): on Windows it counts every process in the run's Job Object, on POSIX only descendants that were waited for (orphans reparented to init are lost). `key` is the first 16 hex characters of a SHA-256 over the project folder and the full command, so equal commands in one project share a key and no command text, path or argument is stored. Accepted limits: a run nested inside a slots run (`ORION_HEAVY_LOCK_HELD`) takes no slots of its own, so it is not counted; a child that loses that variable and waits for an exclusive run holds the line until its `--wait-max`; the RAM check is skipped where RAM cannot be read (macOS); the POSIX code paths are not exercised on Windows.
- `heavy_run_gate.py` (PreToolUse on Bash and PowerShell, for every session and agent) denies a command that starts a test runner outside `orion-run`: pytest (also `python -m pytest`, `uv run`, `poetry run`), `dotnet test`, vitest, jest, `npm|pnpm|yarn test` and `test:*` scripts, `ng test`, karma, `playwright test`, stryker and `dotnet stryker`, plus the project's `heavy_commands` (a list of regexes in `.claude/orion.json`). The reason repeats the whole command with `orion-run -- ` inserted where each run starts, and says to run long test commands in the background. Only the command position counts: a mention in `grep`, `echo`, a commit message, `--help`, `--version`, `--collect-only` or `pip install pytest` passes. A `software-engineer` asking for a full suite (a runner with no test target, or a `heavy_tests` entry) is denied even through `orion-run`: the orchestrator runs it. `"heavy_run_gate": false` in `.claude/orion.json` turns the gate off for a project; an invalid `heavy_commands` entry is skipped with a note; malformed input passes. Also read as runners: `python -m unittest` (also `python -Im pytest`), `hatch test`, `deno test`, `npm it` / `npm install-test`, `tox`, `nox` (always a full suite for a worker), `coverage run -m <runner>`, `yarn|pnpm|bun <runner>` (`yarn jest`), `uv run -- <runner>`, and, in PowerShell, a command after `$x = ` or inside a script block (`Measure-Command { ... }`, `try`/`catch`/`finally`, `& { ... }`). The wrapped command of `orion-run` is everything after its first `--`, whatever options come before. Known limits: nested shells (`bash -c "..."`, `cmd /c "..."`) and a runner inside a quoted `"$(...)"` are not parsed; `$x=cmd` written without a space, and a bare `{ ... }` argument of a mention in PowerShell (`Write-Host {pytest}`), are misread; a PowerShell `jest = 1` (a word, then `=`) is a hashtable entry and passes. Not seen: `make`, `just` (cover them with `heavy_commands`), `Invoke-Expression` / `iex`, `$x =pytest`, `[string]$x = pytest`, `$a, $b = pytest`, `${x} = pytest`, `pwsh -Command "..."` and `cmd /c ...`; `tox -l` / `-a`, `tox list|l|config|c` and `nox -l` / `--list-sessions` only list and pass (only flags before the first `--` count: `tox -- -l` is a real run); `hatch run test` and `deno task test` count as test scripts.

### Machine recorder (opt-in, off by default)
When a machine freezes, nobody knows why unless something was measuring. The recorder writes one line per minute with CPU, memory, page file or swap, disks and the busiest programs.

**Turn it on:** put this in the USER file `~/.claude/orion.json` and start (or resume, or `/clear`) a Claude Code session. Only the literal `true` counts; a project's `.claude/orion.json` can never turn it on.
```json
{ "machine_recorder": true }
```
**Turn it off:** set it to `false` or remove the line. The recorder ends within about one minute. An unreadable or malformed file also means off (it is read twice, 2 s apart, so an editor that is saving does not end it).

- **What runs:** one background process per user and machine, however many sessions there are, at low priority. No startup entry, no scheduled task, no service. `machine_recorder.py` (SessionStart) starts it; when off, that hook reads one file and creates nothing.
- **When it ends by itself:** 30 minutes after the last Claude Code process is gone (closed or crashed). A new session cancels the count. Only sessions that started, resumed, cleared or compacted while the setting was on are registered; a session that was already open before it was turned on does not keep the recorder alive.
- **What is stored, and where:** `~/.claude/state/orion-machine/machine-YYYY-MM-DD.jsonl`, one JSON object per line. Program names only: never command lines, window titles, paths, users or hosts. Nothing leaves the machine. The folder also holds small working files (`sessions.json` has process numbers and start times; `recorder.lock`, `admission.lock`).
- **How long:** the 14 newest days that have data; older daily files are deleted, nothing else. Files are counted, not compared with the clock, so a wrong clock cannot wipe the history. Disk use is about 1 KB per line: about 1.4 MB a day, about 21 MB for 14 days. To delete everything, turn the recorder off, wait a minute and delete the folder.

**How to read it.** Start at the last lines before the freeze:

| Field | What it says |
|---|---|
| `ts`, `gap_s` | When, and the seconds since the previous sample. Much more than 60: the machine was stuck, or asleep |
| `cpu_pct`, `top_cpu`, `top_process` | CPU in use, and who used it (`cores` = average processors in use; by program and by process) |
| `free_ram_gb`, `total_ram_gb`, `top_ram` | Memory left, and who holds it |
| `commit_gb`, `commit_limit_gb`, `swap_used_gb` | Promised memory. Close to the limit: programs fail or the system stalls |
| `pages_in_s`, `pages_out_s` | Memory traffic with the disk. High for minutes: the machine is short of memory |
| `disks` | Per disk: `busy_pct` and `queue` (waiting requests) |
| `processes`, `errors` | Number of processes, and the readings that failed (their field is `null`) |

For example, the last minutes with little free memory (PowerShell 7, or `jq`):
```
Get-Content ~/.claude/state/orion-machine/machine-2030-01-31.jsonl | ConvertFrom-Json | Where-Object free_ram_gb -lt 2 | Select-Object ts, gap_s, cpu_pct, free_ram_gb -Last 10
jq -c 'select(.free_ram_gb < 2) | [.ts, .gap_s, .cpu_pct, .free_ram_gb]' ~/.claude/state/orion-machine/machine-2030-01-31.jsonl | tail
```

**Limits**
- The first line of each run has no rates (`null`): they need two samples. Skip a line that does not parse (a hard reset can cut one).
- Programs that live less than one interval (compilers, test workers) count in `cpu_pct` but appear in no top list. `cpu_pct` well above the sum of `top_cpu` means many short programs.
- While a daily file is locked by another program, or the disk is full, those lines are lost; the recorder goes on.
- macOS has no commit and no disk figures. The recorder was run for real on Windows only; the Linux and macOS code has tests, not a real run.
- If something ends the recorder (a kill, or a Windows job that does not let a process leave it and closes with its session), the next session start, resume, `/clear` or compaction starts it again. Until then nothing is recorded.
- Claude Code older than 2.1.214 does not tell hooks its process number; the nearest parent process named `claude*` is used. When there is none (for example, it runs under the name `node`), the recorder ends 30 minutes after the last session start.
- After a plugin update the running recorder keeps the old code until it ends. It does not block the update. To switch at once, turn it off, wait a minute, turn it on and resume a session.
- A home folder shared by several machines or containers has one recorder, on one of them.
- Several user settings live in the same file: keep it one valid JSON object, saved as UTF-8 without a byte order mark.
- To see why it does not start, run `python -I <plugin>/hooks/machine_recorder.py --run` by hand and read the message (Ctrl+C ends it).

### Research source gate
`research_source_gate.py` (PreToolUse on `WebFetch`) makes Claude Code ask the user (`permissionDecision: "ask"`, reason names the host) before fetching a host outside `skills/research/domains.txt` and `research_domains`. Listed hosts and their subdomains pass untouched. Userinfo, port, case, a trailing dot and punycode are normalised, a backslash is read as a slash, and `evilgithub.com` does not match `github.com`. It never denies: an internal error prints nothing and the normal permission flow applies. `WebSearch` is not gated.

### Brief gate (blocks)
`split_task_gate.py` (PreToolUse on Agent/Task) also checks the brief of every `software-engineer` and `architecture-reviewer` launch (with or without the `orion:` prefix). Other agent types are never touched. It denies the launch (exit 2, the fix on stderr, with the rule quoted from skill `orion:risk-levels`, "Which tests to run") when:
- the brief has no `Risk: <High|Medium|Low> (trigger: <why>)` line, or no `Tests: <scope>` line. Each is one line at the start of a line (an optional list bullet `-` or `*` and `**` or `__` around the key are fine, as in `- **Risk:** Medium (trigger: parser)`; keys are case-insensitive and may have a space before the colon). The risk line needs the level word, ending at a space, `(`, `,` or the end of the line (`Medium-High` is refused), and some text after `trigger:` on the same line (`Risk: Medium, trigger: new hook` passes; `Risk: Medium` or `Risk: Medium (trigger: )` do not). `Tests:` needs some text after the colon on the same line. The software-engineer still needs its `Task:` line, checked first;
- the **`Tests:` line** (and the indented lines that continue it; nothing else of the brief is read, so findings, context and quotes may mention anything) asks for the full suite: "full/whole/entire/complete suite", "suite in full", "whole tests folder", "all/every test in the repo/project/solution/codebase", or a test command with no filter option (`-k`, `-m`, `--filter`, `--lf`...) and no argument other than `.` or a top-level `tests`/`test` folder. The commands are `pytest`, `dotnet test`, `vitest`, `jest`, `tox`, `npm test`/`npm t`, `make test`, `cargo test`, `mvn test` and `go test`. `pytest tests/hooks -x`, `pytest hooks`, `npm test -- --run src/parser` and `dotnet test App.csproj` name an area, so they pass; `dotnet test App.sln` is a full run;
- the Tests line names a test listed in `heavy_tests`;
- the Tests line asks for hand-made mutants ("by hand" or "manual" within 30 characters of "mutant") instead of `orion-mutate`.

A phrase with never/not/no/don't/avoid/without/skip/leave/exclude/instead of, or "the orchestrator runs/keeps/owns", in the six words before it, or "stays with / left for / for the orchestrator" right after it, in the same sentence, does not count.

**This is a lint, not a parser.** Known gaps, accepted: other phrasings and languages ("all of the tests", "every test", a suite named only by its folder), other runners (`gradle test`, `rspec`...), a request outside the Tests line, Unicode lookalikes, and "No excuses, run the full suite" (the word "No" excuses it). The orchestrator is not adversarial; the lint catches the usual slips, the reviewer catches the rest. The count of denies and false positives in the log is the measure.

**Override:** a line `Tests-override: <reason of at least 10 characters>` (at the start of a line) lets a brief name a heavy run on purpose. It covers only the three content rules above, never the missing `Risk:` / `Tests:` lines. The launch is allowed, logged with rule `override`, and a one-line reminder that heavy runs belong to the orchestrator is added to `additionalContext`. The size warning for `Task: single` stays a warning.

An error in the brief gate never blocks a launch and never changes the Task-line gate (which stays fail-closed).
Every deny and every override appends one line to `.claude/orion-brief-lint.jsonl`: `{"date", "agent", "rule", "phrase", "action"}`. `rule` is `missing_risk`, `missing_tests`, `full_suite`, `heavy_test`, `manual_mutants` or `override`; `action` is `deny` or `override`. The phrase is the matched text, cut to 80 characters (empty for a missing line); for a test command it is only the command and its first argument, with any `=value` removed; for an override it is `<rule>: <phrase>`. Nothing else of the brief is logged. Count denies, overrides and false positives there over a few stages; the file is local, do not commit it.
