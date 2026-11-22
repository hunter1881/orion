---
name: agent-efficiency
description: "Token and time efficiency rules for orchestrators, workers and reviewers: waiting for long runs, reading, images, unattended runs, splitting stages, measuring hand-backs. Use when briefing or running any subagent or long command."
---

# Efficiency of agents without losing quality (all projects)

Decision 2026-11-18, after measuring 69 subagent transcripts of one project: 19% of all context tokens were agents polling their own tests, the average context was 263k tokens per call, and the base context of a subagent was ~45k before it read anything. Quality locks (tests, independent reviewer, mutants, human approval) were never the waste and stay as they are.

## Why it matters
- The model is stateless: every step re-sends the agent's whole conversation, so a step late in a long task costs many times a step at the start.
- Subagents get a **5-minute** prompt-cache TTL even on a subscription (the main conversation gets 1 h). After a longer gap, the next request re-reads the full context uncached (https://code.claude.com/docs/en/prompt-caching, checked 2026-11-18).

## Rules for every orchestrator, worker and reviewer
- **Waiting:** a run over ~5 minutes goes to the background with the Bash tool's `run_in_background` parameter and the agent ends its turn; the harness wakes it when the command exits. Never `sleep` loops, log-tail polling, `&`, `nohup` or `Start-Process` (the harness cannot wake an agent for those). Read only the summary line of a log.
- **Unattended runs** (headless `claude -p`, CI, scheduled jobs): nobody wakes an orchestrator that ended its turn, and background tasks are killed 10 min after the last turn. There, wait for agents and long commands in the foreground (benchmark 2026-11-20: 3 of 4 runs stalled this way).
- **One role per slow suite:** the worker runs it once and hands over its log; the orchestrator does not re-run a green suite (it runs only what was not run or what it concretely doubts); the reviewer runs fast tests, its attacks and the slow tests its findings touch.
- **Reading:** `grep -n` (or the LSP tool when a code-intelligence plugin is enabled) first, then only the lines needed; never re-dump a file already read. An agent with a `tools:` list gets LSP only if `LSP` is in that list: add it to every code agent (found 2026-11-18: 0 LSP calls in 277 agent transcripts because no agent had it).
- **Images:** workers open only the crops they need, downscaled, never the same one twice; the orchestrator does the full visual pass and the human approves.
- **Repeated probes** become small tested tools in the project instead of inline scripts retyped by each agent.
- **Temp files** only where the project's rules say; state it in every brief.
- **Least tools:** an agent that never uses a connector withholds it (`disallowedTools: mcp__<server>`).
- **Split big stages at natural seams**, each a fresh agent. No hard token cap: a cut task leaves the project's stage state file current (the project's own stage file; where the project defines none, a `HANDOFF.md`: done, pending, commands, files, decisions, traps) and stops only at a clean point.
- **Resume the same reviewer** for a re-review when the gap is short; after a long gap a fresh reviewer with only the diff and the findings may be cheaper.
- **Measure every hand-back:** tool uses, tokens and minutes of each worker and reviewer go to the project's single rounds log, written by the plugin hook `rounds_log.py` from the native telemetry (or, for background agents, the agent transcript), never estimated, so savings are proven, not assumed.
- **Agents do not copy this rule** into their definitions; they point here and add only their project's paths.

## Not adopted (on purpose)
- `omitClaudeMd` for coding agents: it would drop the global quality rules.
- Path-scoping skill `orion:accessibility`: it is the user's top priority; not worth the risk.
- A 1-hour subagent cache TTL: kept as a possible improvement for projects with long waits (video rendering); most projects do not have them.
