# orion (trial)

A Claude Code plugin that packages a risk-based multi-agent development process:
- risk levels that decide how much review a change gets;
- a worker and an independent reviewer;
- correction-round locks (snapshot, red-green, sealed attacks, test-change control);
- a task-splitting gate, a write gate for read-only agents and a heavy-run gate (one test run at a time per machine);
- process monitoring.

The plugin lives in `plugins/orion/`. Its README, `plugins/orion/README.md`, is the single description of its contents, hooks, settings, requirements and checks; this file only points there, so the two cannot drift apart.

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

## Check
See "Check" in `plugins/orion/README.md`.

## Not part of this plugin, on purpose
Commits, pushes and their permissions belong to each environment. The plugin never blocks, gates or logs a commit or a push.
