# orion (trial)

A Claude Code plugin that packages a risk-based multi-agent development process:
- risk levels that decide how much review a change gets;
- a worker and an independent reviewer;
- correction-round locks (snapshot, red-green, sealed attacks, test-change control);
- a task-splitting gate and a write gate for read-only agents;
- process monitoring.

It replaces about 8k tokens of always-loaded global rules with about 1.8k tokens: skill descriptions plus a short session-start text. The detail loads only when used.

## Contents
- `skills/` holds 16 skills: risk-levels, subagent-models, agent-efficiency, multi-agent-orchestration, software-quality, simplicity, security, accessibility, orchestrate-stages, correction-round, threat-analysis, agent-cost-audit, process-monitor, research, clarify-plan and qa.
- `agents/` holds 4 agents: the `software-engineer` worker, the `architecture-reviewer` reviewer, the `researcher` and the `qa-engineer` (the last two run only when asked).
- `hooks/` holds these hooks:
  - session start (the core facts);
  - split gate;
  - write gate (per agent: the reviewer writes only its memory, `.cache/` and `.tmp/`; the researcher only `.tmp/research/`; QA only `.tmp/qa/` and new spec files under test folders (never an existing file); it also works inside git worktrees; shell writes are not inspected);
  - usage log;
  - rounds log and its reminder;
  - background-task check.

  Their tests are in `hooks/tests/`.
- `docs/WORKFLOW.md` shows the flow end to end, with diagrams.
- `docs/decisions/` holds the evidence behind the rules.
- `docs/MONITORING.md` explains how to check that the skills are actually used, and which alternatives to evaluate.

## Install (one repo, project scope)
From GitHub (private repo: the machine must be logged in to GitHub with access to it):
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
python -m pytest hooks/tests skills/correction-round/scripts -q
```

## Requirements
- **Python:** the hooks need Python 3.9 or newer; the correction-round tools (`round_guard.py`, which reads TOML with `tomllib`) need 3.11 or newer and say so when started on an older one. `orion-mutate` has no 3.10+ syntax (checked by parsing it as 3.9, not by running it on 3.9); its Python engine uses 3.11 features when present. Python must be on PATH as `python` or `python3`. The launcher caches the interpreter it found (in the plugin data folder, else a per-user cache folder; nothing is cached when no per-user folder is known) and checks it again at every session start: a broken interpreter is replaced or the cache deleted, with the visible "gates are off" line; between two session starts a cached interpreter that breaks leaves the gates off. Hooks run through the launcher `hooks/run-hook.cmd` (a cmd/sh polyglot, so it works on Windows with or without Git Bash, and on macOS and Linux). The launcher takes the hook by name (`./run-hook.cmd <name>.py`, after a `cd` into the hooks folder), refuses anything that is not a plain `<name>.py` there, tries `python` then `python3`, skips any that does not run or is older than 3.9, and caches the interpreter path (`orion-hooks-python.txt` in `CLAUDE_PLUGIN_DATA`, else `LOCALAPPDATA` or `TEMP` on Windows, else `XDG_CACHE_HOME` or `~/.cache`); a cached interpreter that no longer exists is looked up again. Without a usable Python the hooks fail open, so **no gate blocks anything**; the SessionStart hook then prints one visible line saying so. A hook that fails to start never blocks a tool call (`onFailure: continue` on the PreToolUse hooks; needs Claude Code 2.1.295 or newer). **Known limit:** under Git Bash on Windows, a plugin folder whose path contains `(` or `&` makes the launcher fail to start (Git Bash passes the unquoted path to cmd.exe); the gates are then off for that install. Spaces and other characters work in Git Bash, pwsh and Windows PowerShell 5.1. Check with `python --version` in the shell Claude Code uses.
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

## Rounds log
- `rounds_log.py` (PostToolUse on Agent, SubagentStop) appends one row per finished worker or reviewer with the measured fields: date, role, model, agent id, tokens (the context of the final request, as `totalTokens`), minutes and tool uses. One row per agent id; append-only under a lock file.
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
