# orion (trial)

A Claude Code plugin that packages a risk-based multi-agent development process:
- risk levels that decide how much review a change gets;
- a worker and an independent reviewer;
- correction-round locks (snapshot, red-green, sealed attacks, test-change control);
- gates for task splitting and for reviewed commits;
- process monitoring.

It replaces about 8k tokens of always-loaded global rules with about 1.8k tokens: skill descriptions plus a short session-start text. The detail loads only when used.

## Contents
- `skills/` holds 13 skills. The process rules (risk-levels, subagent-models, agent-efficiency, multi-agent-orchestration, software-quality, simplicity, security, accessibility) became skills, alongside orchestrate-stages, correction-round, threat-analysis, agent-cost-audit and process-monitor.
- `agents/` holds the `software-engineer` worker and the `architecture-reviewer` reviewer.
- `hooks/` holds these hooks:
  - session start (the core facts);
  - split gate;
  - commit review gate;
  - reviewer write gate;
  - usage log;
  - subagent stop report.

  Their tests are in `hooks/tests/`.
- `docs/WORKFLOW.md` shows the flow end to end, with diagrams.
- `docs/decisions/` holds the evidence behind the rules.
- `docs/MONITORING.md` explains how to check that the skills are actually used, and which alternatives to evaluate.

## Install (one repo, project scope)
From GitHub (private repo: the machine must be logged in to GitHub with access to it):
```
claude plugin marketplace add hunter1881/orion --scope project
claude plugin install orion@orion-marketplace --scope project
```
From a local clone:
```
claude plugin marketplace add F:/orion --scope project
claude plugin install orion@orion-marketplace --scope project
```
Commit `.claude/settings.json` so the repo declares the plugin.

## Check
```
claude plugin validate F:/orion
claude --plugin-dir F:/orion/plugins/orion plugin details orion
python -m pytest hooks/tests skills/correction-round/scripts -q
```

## Requirements
- Python 3 on PATH as `python`, used by the hooks. Without it the hooks fail open, so **no gate blocks anything**. Check with `python --version` in the shell Claude Code uses.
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

## Rounds log reminder
`rounds_reminder.py` reads `ROUNDS.csv` or `docs/ROUNDS.csv` (English or Spanish column names). Optional `.claude/orion.json`:
```json
{
  "rounds_log": "path/to/rounds.csv",
  "rounds_tracked_agents": ["my-extra-agent"],
  "rounds_fixed_values_from": "YYYY-MM-DD"
}
```
- `rounds_log` sets another log location.
- `rounds_tracked_agents` adds subagent types to watch, besides the worker and the reviewer.
- `rounds_fixed_values_from` turns on the fixed English values check (role, level, verdict) for a log with Spanish columns. It is always on, from the first date, for a log with English columns.