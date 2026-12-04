# orion (trial)

A Claude Code plugin that packages a risk-based multi-agent development process:
- risk levels that decide how much review a change gets;
- a worker and an independent reviewer;
- correction-round locks (snapshot, red-green, sealed attacks, test-change control);
- a brief and task-splitting gate, a write gate for read-only agents, a research source gate and a heavy-run gate (by default, one test run at a time per machine);
- process monitoring.

The plugin lives in `plugins/orion/`. Its README, `plugins/orion/README.md`, is the single description of its contents, hooks, settings, requirements and checks; this file only points there, so the two cannot drift apart.

## Before you install
- Claude Code 2.1.295 or newer, and git.
- Python 3.11 or newer on PATH as `python` or `python3` (the hooks alone run on 3.9). Check with `python --version`. **Without Python the gates are off**, and the session start says so.
- Optional: language-server plugins and MCP servers, listed in `plugins/orion/README.md`.

## Install
While the GitHub repository is private, its owner must give your GitHub account access, and your machine must be logged in to GitHub (for example with `gh auth login`).

For all your projects (user scope):
```
claude plugin marketplace add <owner>/<repo>
claude plugin install orion@orion-marketplace
```
For one project only (project scope), run this inside that project:
```
claude plugin marketplace add <owner>/<repo> --scope project
claude plugin install orion@orion-marketplace --scope project
```
From a local clone:
```
claude plugin marketplace add <path-to-clone> --scope project
claude plugin install orion@orion-marketplace --scope project
```
With project scope, commit `.claude/settings.json` so the repo declares the plugin.

Then start a new Claude Code session: hooks load when a session starts.

## First use
Ask for a change as usual, for example "add a CSV export to the report page". Claude should:
1. set a risk level (Low, Medium or High);
2. at Low, make the change directly; at Medium or High, agree on a plan with you first;
3. at Medium or High, have a worker agent build it and an independent reviewer check it.

If it skips a step, ask for it by name, for example "use orion:risk-levels". `plugins/orion/docs/WORKFLOW.md` shows the whole flow with diagrams.

## What changes in your sessions
- **Test commands must go through `orion-run`.** A bare `pytest`, `npm test` or `dotnet test` started by Claude is denied, and the message gives the corrected command. Tests you run in your own terminal are not affected. To turn this off in a project, put `{ "heavy_run_gate": false }` in its `.claude/orion.json`.
- **Claude asks you before it fetches a web page** outside a curated list of documentation sites.
- **Medium and High changes use more tokens and time**, because a second agent reviews them.
- **Files it writes in your project:** `ROUNDS.csv` (one row per worker or reviewer round) and `.claude/orion-brief-lint.jsonl` (do not commit this one). Agents also use `.tmp/` and `.cache/`.
- **Files it writes in your home folder:** local logs under `~/.claude/state/`. The plugin's hooks send nothing over the network.

All settings are optional; see "Settings" in `plugins/orion/README.md`.

## Update, turn off, remove
```
claude plugin marketplace update orion-marketplace
claude plugin update orion@orion-marketplace
claude plugin disable orion@orion-marketplace
claude plugin uninstall orion@orion-marketplace
```
For a project-scope install, add `--scope project` to the last three. Start a new session afterwards.

## Check
See "Check" in `plugins/orion/README.md`.

## Not part of this plugin, on purpose
Commits, pushes and their permissions belong to each environment. The plugin never blocks, gates or logs a commit or a push.

## License
MIT, see `LICENSE`.
