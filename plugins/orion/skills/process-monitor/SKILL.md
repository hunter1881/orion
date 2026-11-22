---
name: process-monitor
description: "Check whether the orion process was actually followed (risk skill used, reviewer launched, task split) and which skills are never invoked. Use when the user asks how the process is being used, after a big stage, or during the plugin trial."
---

# Process monitor

The plugin logs every Skill call and every Agent launch to `~/.claude/state/orion-usage.jsonl`, through the hook `usage_log.py`. Nothing is written inside the repository.

Run:
```
python -I ${CLAUDE_SKILL_DIR}/scripts/monitor.py [--project <part of the path>] [--last 20]
```

## What it reports per session
- `NO-RISK-SKILL`: a worker was launched without `orion:risk-levels` or `orion:orchestrate-stages` being invoked first.
- `NO-REVIEWER`: a worker was launched and no reviewer was launched in the same session.
- `NO-TASK-LINE`: a worker launch had no `Task:` line. The split gate should have blocked it, so this means the gate failed.

At the end it lists **skills never invoked** in the period. Each one is a candidate for a better description, for preloading into an agent, or for a line in the session-start text.

## Limits
- It sees what was invoked, not whether the skill's content was followed. Read the round log and the reviewer's verdicts for that.
- Skills preloaded into an agent through the `skills:` field are not logged as Skill calls. A misspelled preload name is skipped silently by Claude Code, so check with `claude plugin details orion`.
