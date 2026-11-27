---
name: orchestrate-stages
description: "Procedure for orchestrating work with subagents by stages (assignment, construction, independent review, correction and approval), with locks and the right model. Use when planning or launching big work with subagents, or when receiving the report of a worker or reviewer."
---

# Orchestrate stages with subagents

It is the complement of the skill `orion:multi-agent-orchestration`. The model of each subagent is chosen with skill `orion:subagent-models`.

Basis, consulted on 2026-11-11 and 2026-11-12:
- Anthropic, "Building effective agents": orchestrator-workers and evaluator-optimizer.
- Anthropic, "How we built our multi-agent research system".
- Claude Code documentation: sub-agents, memory, hooks and permissions.

## 1. The assignment (it is the only thing the subagent knows)
The subagent does not see the conversation, so the assignment carries everything it needs:
1. goal;
2. measurable exit criteria;
3. format of the answer;
4. files and sources to start from, pointed to, not copied;
5. tools that are worth using;
6. limits: what not to touch, what was already ruled out, what the user decides;
7. an effort budget proportional to the task;
   - **Keep it short (decision 2026-11-16):** the subagent already loads CLAUDE.md, the state file and the rules. Point to files instead of retelling them, and ask for a report of at most ~30 lines with numbers and paths (detail goes to a file).
8. the **risk level** (high, medium or low) and the trigger that activated it, according to the skill `orion:risk-levels`. Written as one line `Risk: <High|Medium|Low> (trigger: <why>)`, plus one line `Tests: <scope>` naming the tests this agent runs (its new tests and the touched area; for a reviewer, fast tests and its attacks) and any never-skip set. The plugin hook `split_task_gate.py` denies a `software-engineer` or `architecture-reviewer` launch without both lines, and one whose `Tests:` line asks for the full suite, a test listed in `heavy_tests`, or hand-made mutants (for those three only, a line `Tests-override: <reason>` says the heavy run is on purpose; it is logged). Only the Tests line is read, so findings and context in the brief may mention a heavy run freely. At low level no reviewer is launched: the orchestrator reads the diff and runs lint and tests of the area.

**If the task deletes, moves or protects data, or receives paths**, the first assignment asks to follow the skill `orion:threat-analysis` and deliver its table. At High the reviewer attacks all the rows in the first pass; at Medium it attacks only the rows the worker's tests do not cover. Lesson of 2026-11-12: without that, a phase went back and forth 6 times, one finding of the same family per round.

## 2. Cycle of each stage
1. **Assignment.** For Medium or High work, first clarify the plan with the user in the main conversation (skill `orion:clarify-plan`: at most 3 questions per turn, acceptance criteria with IDs, data and limits); the assignment is built from that plan.
2. **The worker scopes, then builds.**
   - **Step 0, read-only scope (decision 2026-11-24):** before writing code, the worker lists the touch points (files, functions, tests) with counts and estimates files and minutes. Above the task budget (~15 minutes or ~5 files) it writes no code: it hands back a split proposal (`Task: 1 of M` …, each with its files and tests), and the orchestrator launches those tasks to fresh agents. Reason: a task labelled «single» touched 7 couplings, ran 2 h 16 min and reached 414k context.
   - It runs only its new tests and the touched area's tests; the orchestrator runs the full fast suite once per batch, at integration, and every heavy run one at a time (skill `orion:risk-levels`, Which tests to run). The brief names the project's never-skip test sets.
   - **Step 0b, research (decision 2026-11-27):** for a new feature, rule or design, or a bug whose cause is a design decision, at Medium and High, the worker writes the References note of skill `orion:research` before code (section 4).
   - Before delivering (Medium only; at High the reviewer runs the mutants), it tries to break its own tests and reports how many traps detected them.
3. **The reviewer verifies on its own.** Runs the tests itself and judges the result, not the path.
4. **If it rejects, the same worker fixes**, written to by message so that it keeps its context, **unless its context is already above ~250k tokens** (skill `orion:agent-efficiency`, context alarm): then the round goes to a **fresh** worker with the snapshot ref, the findings, the reviewer's sealed scripts and the stage state file. The locks below make that safe. (Whether a fresh worker with a handoff beats the original one below the threshold is still being measured; until then the same worker stays the default.)
   - Before writing to it, the orchestrator takes the snapshot of the delivered code (`snapshot <stage>-r<N>`) and gives the worker and the reviewer the ref, the commit id of the snapshot and the digest of the reviewer's seal. The detail is in the skill `orion:correction-round`.
   - It is given the reviewer's attack scripts, and it runs them without modifying them before delivering again.
   - Each hole found becomes a permanent test.
   - It runs the tests of the touched area; the orchestrator runs the full suite once per batch, at integration (skill `orion:risk-levels`, Which tests to run).
   - Then it goes back to the **same** reviewer.
**Task size (2026-11-20):** split work into tasks a worker finishes in about 15 minutes;
- **Before sending any assignment, split it (decision 2026-11-20):** one task per family of findings or per independent piece (for example "close the 3 major findings" and "route the 4 unsafe writes through the write gate"), each to a **fresh** agent that starts from the stage state file. Reason, measured on one round-2 worker (Opus, one big task): its context grew from 49k to 216k tokens, 40 of 102 calls were searching code, US$ 5.7 API-equivalent. Expected saving of a split: a third to a half (an estimate until measured). Tag split tasks with `split` in the `note` of the rounds log so the saving is measured, not assumed. Every worker brief carries a line `Task: N of M` or `Task: single, estimate: <F> files, <M> min, reason: <why>`; the plugin hook `split_task_gate.py` blocks a `software-engineer` launch without a Task line, and warns the orchestrator (without blocking) when a «single» task has no estimate or its estimate is above the budget (~15 min or ~5 files). A label is not a size: estimate from the touch points, not from the wish.
- A worker may chain tasks only when they are small and share the same files; otherwise each task gets a fresh agent. The stage state file is kept current after each task; the orchestrator commits what was approved. A small project (one module, under ~500 lines) is one worker, not several stages.

**Medium feature work (decision 2026-11-22, from the API benchmark):** for a new feature at Medium (endpoints, UI, queries), the orchestrator first writes a short plan in the stage state file: the tasks in order, each about 15 minutes, each with its acceptance tests and the files it owns. It launches one fresh Sonnet worker per task (`Task: N of M`), commits each approved task, and runs **one** reviewer on the whole diff at the end. Every worker brief says: build only what the spec or the plan asks; extra machinery (retries, extra layers, options nobody asked for) is a finding, not a bonus.

**One review per stage (decision 2026-11-16, to save time and tokens):**
   - The reviewer checks the diff and the risky paths, and skips style ("a reviewer asked to find problems always finds something").
   - "Approved with minor changes": the orchestrator applies the minors itself and runs the area's tests. No new round.
   - A second round only for blocking or major findings, and it measures only the fix.
   - **When rounds continue and when the user decides (decision 2026-11-27, replaces the fixed cap of 3):** correction rounds continue without asking while the reviewer reports blocking or major findings tagged `natural` (ordinary code could hit them). The orchestrator stops and brings the user the choice only when:
     - a finding is tagged `family_repeat` for the second time in the stage: the class keeps reopening, so propose closing it by design (a different approach, not one more case); or
     - every remaining finding is tagged `crafted` (needs a deliberate trick): propose accepting it as a recorded risk; or
     - the stage's subagents pass about US$20 API-equivalent or 6 rounds: report the cost and ask whether to continue.
     The choice offered: close the class by design, re-scope the task, change the model, or accept with a recorded risk. Why: the fixed cap of 3 (data of 2026-11-20: round 4 found 0 in 3 rounds) was overturned on 2026-11-27, when rounds 4-6 of one stage each found real holes and the user said "continue" every time; the class-closing redesign came from the family_repeat signal.
   - This section is the only place for these review rules; rules and agents point here.
   - **QA (only when the user asks; decision 2026-11-27):** after the review, the orchestrator writes the QA charter with the fixed template `skills/qa/charter-template.md` (computed expected values, ranked risks, field matrix, timed charters) from the plan (acceptance criteria, data-and-limits table, risks, test environment, time box), launches `orion:qa-engineer` (skill `orion:qa`), and triages its report with judgement: a *suspected* defect is re-checked before it becomes a task, and the agent's recommendation is information, not a decision.
5. **Before the approval counts**, a stage that changes what the product shows or sounds needs the full real output reviewed whole and seen by the user; a new command needs one real run on the user's machine (skill `orion:risk-levels`, "Real use before merge", with its evidence).
6. **With the approval** the stage is integrated (workers and reviewers never commit; when and how changes are committed and pushed is set by the user in each environment; this plugin does not set or enforce it) and the project state is updated. Only then does the next stage start.

**Rounds log (topic E of the audit, 2026-11-13):** one row per worker or reviewer round in the project's rounds CSV (`ROUNDS.csv` or `docs/ROUNDS.csv`, or `rounds_log` in `.claude/orion.json`). Columns: `date,stage,round,role,model,level,verdict,blocking,major,minor,red_green,tokens,duration_min,defects_after_approval,note,agent,tool_uses,mutants` (`agent` = the subagent id). It is the project's only cost log.
- **The plugin hook `rounds_log.py` writes the row** when the agent finishes (foreground or background), with the measured fields: `date`, `role`, `model`, `agent`, `tokens` (the context of the agent's final request, as in the hand-back notice), `duration_min`, `tool_uses`. Do not write or edit rows by hand.
- **The orchestrator only sets the judgment fields**, when closing the round: `orion-round <agent-id> --stage S --round N --level L --verdict V [--blocking N --major N --minor N --red-green TEXT --note TEXT --mutants D/S]`. Each option replaces its field (repeat an earlier note to keep it). It refuses an unknown id and values outside the fixed sets.
- `mutants` = `detected/survivors` of the mutant pass of that round (worker at Medium, reviewer at High); empty if none ran.
- Fixed values (checked by the SessionStart hook): `role` worker, reviewer, orchestrator, visual-reviewer, user; `level` low, medium, high; `verdict` delivered, approved, approved-with-minors, rejected, stopped.
- **Defects after approval (2026-11-18: the column had stayed empty in 88 of 88 rows, because nothing asked for it after the approval).** Whenever a later stage, a visual gate or the user finds a defect in code or look that a stage already approved, the orchestrator records it on that stage's approval row with `orion-round --set-defects <agent-id> N`, or `orion-round <agent-id> --defects-after-approval N --note "<the fixing commit>"`. When the next stage in the same area closes with none, it writes 0; and when the user approves a full render of an area, every approval of that area still empty gets 0. Empty means "not checked yet", 0 means "checked, none".
- The plugin's SessionStart hook `rounds_reminder.py` lists finished rounds without a row and approvals still unchecked; clear that list before launching the next stage.

If after two rounds the findings are still of the same family, the orchestrator changes the assignment: it asks to close the whole class, not the case.

## 3. Verify before believing
- The orchestrator checks by itself at least one key number of each report, such as a hash, a test count or a restored file.
- No stage is considered finished with red tests, with skipped checks or with references regenerated to cover up a difference.
- A red-green that cannot be verified, because there is no snapshot of the previous code, is reported as "not verifiable". It is never taken as verified.

## 4. Research (mandatory step 0b, decision 2026-11-27)
- **Before code**, after the read-only scope, every Medium or High stage that adds a feature, rule or design, or fixes a bug whose cause is a design decision, writes a **References** note: the established method, sources with URL and date, why it fits. Which sources, how (context7 only for library docs, the web only from the curated list, permission for other domains) and the note format: skill `orion:research`. The reviewer rejects a stage that needed the note and has none, or whose code does not follow it.

**Also investigate, at any level:**
- when using a library, API, CLI or configuration for the first time, or after some time;
- when in doubt about version, syntax or license;
- before a decision that is hard to reverse;
- when something fails with no obvious cause;
- when the assignment asks for it.

**Not needed:** for the project's own logic, for mechanical changes, for what was already verified in the same task, or for general concepts.

A better idea is proposed with its source and its date; it is not applied silently. APIs, versions or licenses are not invented.

## 5. Parallel
- Independent tasks go in parallel, 3 to 5 at a time. Stages that depend on each other go in order.
- **On the same working tree**, there are three options:
  - a worktree or a branch per phase;
  - files that do not cross and are committed separately;
  - in parallel, only what does not touch code: research, inventories and reviews.
- Lesson of 2026-11-11: two phases at once mixed their changes, and an invalid TOML from one broke the tests of the other while the reviewer was measuring.
- Code that a reviewer is measuring at that moment is not modified.

### Direct branch or worktrees (decision 2026-11-13)
A worktree is a separate copy of the repository, on its own branch. The orchestrator decides the form in each assignment and tells the user in one line, with the reason.

| Situation | Form |
|---|---|
| A single code task at a time, or in parallel only what does not touch code | **Direct branch** (the usual one) |
| 2 or more code tasks in parallel that touch different files | **One worktree per task** (`isolation: "worktree"` of the agent) |
| A stage branch must be the base (later tasks build on earlier ones not yet in the default branch) | A worktree the orchestrator creates on that branch (`git worktree add`); the native isolation branches from the default branch |
| A worker fixes while another reviewer measures something else | **Worktree** for the worker |
| Experiment that may be discarded | **Worktree**: it is deleted without touching the branch |
| Several tasks on the **same file** | **In order**, direct branch or a single worktree. In parallel they collide when merging |
| The task needs data that git does not store (audio, `.venv`, caches, untracked evidence) | Direct branch, or the assignment says how to reach that data from the worktree, read-only |

**Worktree rules:**
- **Before the first use on a machine,** check with `git worktree list` where it landed. If it falls on a disk the environment restricts (for example a full system drive), it is moved or not used.
- **Each worktree has its own environment** (for example `uv sync`). The tools' cache goes on the allowed disk.
- **Shared files** (a configuration TOML, the project state): each task writes only in its own section, so that merging does not collide.
- **Only what the reviewer approved is merged,** one worktree at a time. After each merge: the fast tests plus any set the project's rules make mandatory; the slow tier only if the merge resolved code conflicts or touched code the slow tests exercise. Any collision is resolved before the next merge.
- **Commits and pushes follow the user's environment rules**, as on the direct branch. When finished, the worktree and its branch are deleted.
- **Heavy processes on the same machine** (browser, render) continue to be limited even if each task has its own copy.
