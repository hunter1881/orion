---
name: agent-cost-audit
description: "Measure where subagent tokens go (waiting/polling, reading, tests, edits, images) from the transcripts of a session, and list the most expensive agents. Use when an agent's token count looks high, after a big multi-agent stage, or before changing the process to save tokens."
---

# Agent cost audit

Rule behind it: skill `orion:agent-efficiency`. Measure first; change the process only where the numbers say.

1. Find the session's subagent transcripts: `~/.claude/projects/<project-slug>/<session-id>/subagents/agent-*.jsonl` (the orchestrator's own is `<session-id>.jsonl`).
2. Run: `python -I ${CLAUDE_SKILL_DIR}/scripts/audit_agents.py "<.../<session-id>/subagents>"`.
   It prints the share of context tokens per kind of step and the top agents by total context, calls and max context.
3. If the environment logs agent stops (for example a user-level SubagentStop hook writing `~/.claude/logs/agent_stop.jsonl`), read it too: uncommitted changes and processes each agent left behind.
4. Report to the user: the numbers, the biggest avoidable share, and one or two concrete fixes. Do not change configuration without the user's decision.

## One agent, for its rounds-log row
`python -I ${CLAUDE_SKILL_DIR}/scripts/round_usage.py "<.../<session-id>/subagents>" <agent id>` prints `tool_uses`, `tokens` and `minutes` for that agent, the same measures as the hand-back notice. Worker and reviewer rows are written by the plugin hook `rounds_log.py`, so this is for other agents or checks. Both use the same `tokens` measure: the context of the last request.
