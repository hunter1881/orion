---
name: agent-efficiency
description: "Token and time efficiency rules for orchestrators, workers and reviewers: waiting for long runs, reading, images, unattended runs, splitting stages, measuring hand-backs. Use when briefing or running any subagent or long command."
---

# Efficiency of agents without losing quality (all projects)

Decision 2026-11-18, after measuring 69 subagent transcripts of one project: 19% of all context tokens were agents polling their own tests, the average context was 263k tokens per call, and the base context of a subagent was ~45k before it read anything. Quality locks (tests, independent reviewer, mutants, human approval) were never the waste and stay as they are.

## Why it matters
- The model is stateless: every step re-sends the agent's whole conversation, so a step late in a long task costs many times a step at the start.
- Subagents get a **5-minute** prompt-cache TTL even on a subscription (the main conversation gets 1 h on a subscription within plan usage, 5 min on an API key). After a longer gap, the next request re-reads the full context uncached. A longer subagent TTL is a choice: setting `subagentPromptCacheTtl` / env `CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL` (`5m` or `1h`), or an agent's `experimental.cacheTtl` frontmatter (a `1h` value is ignored while a subscription uses usage credits) (https://code.claude.com/docs/en/prompt-caching, checked 2026-11-24).

## Rules for every orchestrator, worker and reviewer
- **External tools (decision 2026-11-27):** MCP servers (context7, Playwright, DevTools) and CLIs (Stryker.NET, StrykerJS, test runners) are used as already installed, at any scope (project, local or user). An agent never installs, removes or reconfigures one. If one is missing, or installed without the options Orion recommends, the agent says what it misses, recommends the exact command (the README's "Recommended MCP servers" section and each tool's own message) and continues with the fallback where there is one; the user runs the command.
- **Waiting:** a run over ~5 minutes goes to the background with the Bash tool's `run_in_background` parameter and the agent ends its turn; the harness wakes it when the command exits. Never `sleep` loops, log-tail polling, `&`, `nohup` or `Start-Process` (the harness cannot wake an agent for those). Read only the summary line of a log.
- **Mutants run at low CPU priority by default** (`orion-mutate --priority normal` or `mutate_priority` to change it); disk I/O and memory are not covered, so keep `--jobs` at half the logical processors (threads) or less.
- **No orphan background tasks (2026-11-24: two workers left `until [ -s report.json ]; do sleep …` loops for a report never written, and stayed listed as running for 8-18 h).** Every background wait has its own limit, for example `until [ -s f ] || [ $SECONDS -gt 1800 ]; do …`. Before handing back, an agent stops every background task it started that is still running, and says so in its report.
- **Long output goes to a file (2026-11-23 audit: command output was 42% of all subagent context tokens).** A command that can print more than ~50 lines (renders, builds, test suites, generators) writes to a log file; the agent reads only the summary lines (pass/fail counts, errors, the last lines) and opens the rest only for a failure, with `grep -n`.
- **Context alarm at ~250k tokens (2026-11-23: one worker reached 414k in round 1 and 520k in its correction round).** An agent whose context passes ~250k stops at the next clean point, leaves the stage state file current and hands back; the orchestrator sends the rest to fresh agents (skill `orion:orchestrate-stages`, Task size). The plugin hook `rounds_log.py` warns the orchestrator when a hand-back passes the threshold.
- **Unattended runs** (headless `claude -p`, CI, scheduled jobs): nobody wakes an orchestrator that ended its turn, and background tasks are killed 10 min after the last turn. There, wait for agents and long commands in the foreground (benchmark 2026-11-20: 3 of 4 runs stalled this way).
- **One role per heavy run (decision 2026-11-25, rule in skill `orion:risk-levels`, Which tests to run):** workers run only their new tests and the touched area; the orchestrator runs the full fast suite once per batch and starts every heavy run (full suites, slow tiers, renders, long scans) itself, one at a time on the machine; it does not re-run a green suite. The reviewer runs fast tests, its attacks and the slow tests its findings touch, queued with the orchestrator when they are heavy. Every test run goes through `orion-run -- <command>` (the queue; a hook denies it otherwise), launched in the background when it can take more than a minute.
- **Never search a whole disk** (`find /`, `find C:`, `dir /s C:\`, `Get-ChildItem -Recurse C:\`): search inside the project or a known folder, with a depth or time limit; a whole-disk search on Windows can run for hours (2026-11-27: two orphaned `find /` runs from QA agents). If a tool's output folder is unknown, ask the tool for it or configure it, do not hunt for its files.
- **Reading:** `grep -n` (or the LSP tool when a code-intelligence plugin is enabled) first, then only the lines needed; never re-dump a file already read. An agent with a `tools:` list gets LSP only if `LSP` is in that list: add it to every code agent (found 2026-11-18: 0 LSP calls in 277 agent transcripts because no agent had it).
- **Images:** workers open only the crops they need, downscaled, never the same one twice; the orchestrator does the full visual pass and the human approves.
- **Repeated probes** become small tested tools in the project instead of inline scripts retyped by each agent.
- **Temp files** only where the project's rules say; state it in every brief.
- **Least tools:** an agent that never uses a connector withholds it (`disallowedTools: mcp__<server>`).
- **Split big stages at natural seams**, each a fresh agent. No hard token cap (the ~250k alarm above is a stop-and-split point, not a cap that cuts work mid-step): a cut task leaves the project's stage state file current (the project's own stage file; where the project defines none, a `HANDOFF.md`: done, pending, commands, files, decisions, traps) and stops only at a clean point.
- **Resume the same reviewer** for a re-review when the gap is short; after a long gap a fresh reviewer with only the diff and the findings may be cheaper.
- **Measure every hand-back:** tool uses, tokens and minutes of each worker and reviewer go to the project's single rounds log, written by the plugin hook `rounds_log.py` from the native telemetry (or, for background agents, the agent transcript), never estimated, so savings are proven, not assumed.
- **Agents do not copy this rule** into their definitions; they point here and add only their project's paths.

## Not adopted (on purpose)
- `omitClaudeMd` for coding agents: it would drop the global quality rules.
- Path-scoping skill `orion:accessibility`: it is the user's top priority; not worth the risk.
- A 1-hour subagent cache TTL: kept as a possible improvement for projects with long waits (video rendering); most projects do not have them. Whether it pays is measured first (cache reads vs fresh input per agent, misses after long waits); until then each environment decides with the settings above.
