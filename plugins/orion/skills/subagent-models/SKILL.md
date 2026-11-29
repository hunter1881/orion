---
name: subagent-models
description: "Which model (haiku, sonnet, opus) each subagent uses. Use before every Agent launch to pick or check the model."
---

# Model for each subagent

Decision (2026-11-11): to save tokens, each subagent uses the **smallest model that can do the task well**. A large model is used only when needed.

## Rule
- **First check whether the agent already declares `model`** in its definition (`.claude/agents/*.md`). If it is suitable for the task, do not pass `model`: the value in the call overrides the one in the definition. Worker and reviewer definitions say `sonnet`; at High risk pass `opus` explicitly to the reviewer, and to the worker only in the cases listed under "Default and Opus".
- If the agent does not declare `model`, always pass it explicitly, chosen with the table below, so that it does not inherit the session's model by default.
- `subagent_type: "fork"` always inherits the session's model. Use a fork only when the inherited context is worth that cost.
- In the message to the user, say which model you used and why, in a few words.
- Do not change `effort` on your own: only if the user asks.

## Which model for what

| Model | Typical tasks |
|---|---|
| **haiku** | Mechanical, well-defined tasks: listing or searching files, renaming, converting formats, running a known command and reporting, extracting text, counting or summarizing something short, checking whether a file or a data point exists |
| **sonnet** (default for almost everything) | Programming and debugging scripts, renders and video pipelines; designing SVG or animations; collecting sources on the web and recording their provenance; planning scenes; transcribing and locating passages; reading documents and extracting data with its citation |
| **opus** | Only when an error is costly or the reasoning is delicate: security or data deletion (permissions, paths, file protection; lesson of 2026-11-12: sonnet failed twice at that), independent critical review of an investigation, legal or evidence analysis with nuances, writing or correcting scripts and reports that will be published, big architecture decisions, or a task that already failed with sonnet |

## How to decide
1. Start with the smallest option that can reasonably do it.
2. If the result is published or supports a conclusion (evidence, legality, script), go up one level.
3. If a subagent fails or delivers poor work for lack of capability, relaunch it with the next model up and note why.

## Default and Opus (decision 2026-11-16)
- **Sonnet is the default** for workers and reviewers. **In software work, Opus only at High risk** (triggers: skill `orion:risk-levels`, the only place that lists them) or for a task that already failed with Sonnet. Outside software work, the opus row of the table above still applies (critical review of an investigation, legal or evidence analysis, what will be published).
- **At High (decision 2026-11-28, from the benchmarks of 2026-11-21/22):** the reviewer is Opus; the worker is Sonnet. Pass `opus` to the worker only for concurrency, cryptography or authentication, migration of existing data, a design-ambiguous spec, or after two Sonnet failures on the task. Evidence: on a High task that deletes and moves files, a Sonnet worker with an Opus reviewer matched an all-Opus run (hidden exam 39/39, attacks 70/70, hidden bug caught 2 of 2) in about 60% of the time and at about 40% of the cost, in two runs plus a repeat; the strength of the reviewer is what mattered (Opus reviews caught 4 of 4, Sonnet reviewing Sonnet 1 of 2). The listed exceptions were not benchmarked, so they keep Opus until measured.
- At medium level the review is a Sonnet reviewer or the built-in `/code-review` on the diff, not an Opus reviewer.
- Before delegating at all, check whether the orchestrator can do it directly in a few calls: a fresh agent has to re-learn the context and can be slower and costlier than doing it.
