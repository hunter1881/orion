---
name: multi-agent-orchestration
description: "Roles, locks and commit rules for work with subagents (orchestrator, workers, independent reviewer). Use when deciding whether to delegate, and before any commit of product code."
---

# How to work with subagents (orchestration with locks)

The user asked for it on 2026-11-11 for all their projects: locks and reviews, investigate before deciding, save tokens.
- Procedure (assignment, cycle, review rounds, rounds log, worktrees): skill `orion:orchestrate-stages`.
- Model of each subagent: skill `orion:subagent-models`. Risk level and which tests: skill `orion:risk-levels`. Waiting and reading: skill `orion:agent-efficiency`.

**User's condition:** the method is valid as long as it does **not lower quality**. Agents do not hallucinate, do not make things up and follow the rules. If a choice must be made between quality and savings or speed, quality wins: go up a model or add a review.

## When to use subagents and when not
- **Use them** for independent work in parallel, for reading a lot without filling the main context, and for a review that is not anchored on the author's.
- **Do it directly** if the task takes few calls, if you already know where what you are looking for is, or if the code is so coupled that the context must be shared.
- **Cost:** a multi-agent system spends about 15 times the tokens of a chat (Anthropic). Simplest solution first.

## Roles
- **Orchestrator (the main session):** splits the work, chooses agent and model, decides whether to move on, and checks at least one key number of each report on its own.
- **Workers:** do a bounded task and deliver numbers and evidence.
- **Independent reviewer:** is not the one who did the work; runs the tests on its own and tries to fool them. Its memory keeps only error patterns and thresholds, never accepted decisions.

## Locks
A written rule is context, not a lock. The real locks are tests and references frozen with a hash, hooks, and permissions. What cannot fail is protected with one of those.

## Commits and other decisions
- **Workers and reviewers never commit;** they hand over to the orchestrator. When and how changes are committed and pushed is set by the user in each environment; this plugin does not set or enforce it.
- Spending, publishing and configuration changes belong to the user. If a subagent hits a block, the user is told and their decision is awaited.
- Agent memory keeps only method and traps. It is not evidence.

## Communication with the user
Only what matters: the verdict of each stage, the numbers, the decisions that are theirs, and which model was used and why. No unexplained jargon.

**Cost table at the end of every code task that used subagents.** The final message ends with a small table:
- the task and the risk level chosen;
- one row per agent: role, model, tokens, minutes, and US$;
- a total row.

Rules for the table:
- Tokens, minutes and model come from the hand-back notices or the rounds log, never estimated.
- US$ is computed from the official per-model API prices. If the user is on a subscription plan, label it "API-price reference". If a price is not verified, leave the cell empty.
- Say that the orchestrator's own tokens are not included.
- A task done directly, without subagents, gets one line instead: "done directly, no agents".
