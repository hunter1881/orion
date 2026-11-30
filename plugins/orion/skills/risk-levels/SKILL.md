---
name: risk-levels
description: "Risk level of a code change (High, Medium, Low) and the review and tests each level requires. Use before planning or briefing any change to product code, and whenever deciding whether a reviewer, mutants or red-green are needed."
---

# Risk levels of a change

Decision (2026-11-13), after the multi-agent audit of 11/12 (topic D): a trivial change must not cost the same as a security one. Review is adjusted to the risk, without lowering quality where it matters.

| Level | Triggered if the change touches… | Review | Tests |
|---|---|---|---|
| **High** | Real, hard-to-recover stakes: changed logic that deletes, moves or protects **existing** data or evidence; secrets or authentication; persistence that **writes, migrates or deletes existing data**, caches and their keys, and concurrency, **even in new code** (their bugs are silent and pass normal tests; decision 2026-11-21). Code that only reads stored data, or creates and seeds its own new database, is Medium (benchmark 2026-11-22: a read-only API classed High cost more and came out less clean); spending money; anything that is published | Skill `orion:threat-analysis`, full reviewer (about 20 min of attack) who also runs the mutants | Mandatory red-green, the touched area's tests in full, and only the parts of the suite the change can affect (see "Which tests to run") |
| **Medium** | Any other change to product behavior, including **new code with no users yet** that handles files, paths or external input, unless it adds a cache or concurrency (its safety requirements stay as exit criteria and are tested) | Reviewer focused on what changed (about 10 min of attack); the worker runs the mutants | Red-green on the bugs, tests of the area; the orchestrator runs the full suite once per batch |
| **Low** | Documentation, comments, names with no behavior change, or only new tests | Only the orchestrator: reads the diff and runs lint and tests of the area. No reviewer | Lint and tests of the area |

## Rules
- **Research before code (Medium and High, decision 2026-11-27):** a new feature, rule or design, or a bug whose cause is a design decision, starts with the References note of skill `orion:research`. Low is exempt, and so are point bugs (a wrong number, a typo, a stale test).
- **Mutants run once:** by the worker at Medium, by the reviewer at High. Never both. Use `orion-mutate --base <ref>` (Python, C# and JavaScript/TypeScript: mutates only the changed lines, caps mutants per line and per review, runs in parallel; C# and JS/TS use Stryker.NET and StrykerJS, installed locally in the project) and ONLY it: never hand-written mutation scripts or full-suite loops (they took 23-35 min); for other languages use the project's own tool (benchmark 2026-11-20, `docs/decisions/2026-11-20-b-lite-calibration.md` in the orion plugin).
- **The reviewer starts from the worker's threat table and edge cases.** At Medium it attacks only what the worker's tests do not cover; at High it attacks every row in the first pass. When the time box ends, what was not attacked is listed with a one-line reason: at Medium it does not block approval; at High the orchestrator decides whether to extend the review.
- **Protective tests run in every stage that touches product code**, whatever the test budget says: the tests of hooks, gates, write guards and data protection. Reason (2026-11-20, in the project where this process was built): a protective test sweep stayed red on the main branch for three days unnoticed, because stage test budgets left it out.
- The highest level that is triggered wins. When in doubt, the highest.
- The orchestrator writes the level in the assignment, with the trigger that activated it. The reviewer can raise it, never lower it.
- **Models** for each role: skill `orion:subagent-models` (the only place that says it).
- **Review rounds, minors, re-review scope and when rounds stop:** skill `orion:orchestrate-stages` §2 (the only place that says it). At every level the re-review runs only the tests of what changed plus its attacks, never a suite the worker already ran.
- The rejection criteria and the locks of the skill `orion:correction-round` do not change with the level.
- If the project defines other triggers, they are added to these; they do not replace them.
- **Ask the user about risk only at high level** (decision 2026-11-13): at medium or low level the orchestrator chooses the level, writes it in the assignment and continues without consulting. At high level, the user is told before launching, with the trigger.

## Which tests to run (decision 2026-11-16)
After two ~50-minute full-suite runs for a change that only touched markdown and hooks, the user asked: run only what is needed, so work does not take so long.
- **Worker, per task (decision 2026-11-25):** runs its new tests and the tests of the area the change touches (for example `tests/hooks` for a hook), stops at the first failure (`pytest -x`, `--lf` on re-runs), plus red-green and mutants at the level that asks for them. It never runs the full suite, slow tiers or long scans; its report gives the exact command and its duration.
- **Orchestrator, per batch:** runs the project's full fast suite **once per batch of approved tasks**, at integration (before the commit or merge), not after each task. A single-task stage is a batch of one. Changes limited to configuration, docs or hooks need only their area's tests.
- **Never-skip sets:** the project names the test sets that protect what must never break (for example evidence or security guards) in its rules or as `never_skip_tests` in `.claude/orion.json`. The orchestrator's full run always includes them, and every brief names them so a worker whose change can reach them runs them too.
- **Slow tiers** (tests the project marks slow or serial: renders, browsers, long scans) run in the orchestrator's integration run only when the batch touches code they exercise; otherwise in a periodic full run outside agent working time.
- **One heavy run at a time on a machine:** full suites, slow tiers, renders and long scans are started only by the orchestrator, one after another, never while another heavy run is going. Parallel runs share the CPU (`pytest -n auto` already takes every core) and slow each other down. **Enforced (2026-11-28):** every test run, by anyone, goes through `orion-run -- <command>`, in the background when it is long: it waits its turn on a machine-wide lock, runs at low priority and ends its whole process tree. The hook `heavy_run_gate.py` denies a test run started without it, and a worker's full suite even with it. With `heavy_run_mode: slots` (user config, opt-in) small runs share a CPU and RAM budget and only full suites, slow tiers and unknown commands run alone (plugin README, Resource slots). A project names its other heavy commands (renders, scans) in `heavy_commands` of `.claude/orion.json`. Why: on 2026-11-28 three agents ran test sets with browsers at once and froze the machine; two orphaned test workers were left behind.
- The assignment states which test sets will run and why; the reviewer may add a set if it shows the change can reach it.
- **Why (2026-11-25):** workers on ~15-minute tasks ran 10-75 minute test sets while the orchestrator ran the ~31-minute full suite at the same time on the same machine. Large projects split testing the same way: a small subset per change, the full run at integration (Google presubmit/postsubmit; Fowler's deployment pipeline). Automatic impact selection (for example pytest-testmon) is not the gate: it does not track data files or external tools.
- How to wait for long runs: skill `orion:agent-efficiency`.

## Real use before merge (decision 2026-11-21; applies at every level)
1. **A change to what a product shows or sounds** (video, UI, report, audio) is not merged until the orchestrator has produced the **full real output** (not samples or segments), reviewed it whole (dense strip or full pass), and the **user has seen it and agreed**. The project names which outputs count.
2. **A new command or tool the user will run** is run **once for real on the user's machine**, with its real inputs, before it is approved. Automated tests alone do not approve it.

**Why (evidence, do not remove without new evidence):** on 2026-11-21, three defects passed tests and an independent review and reached the user. None was caught until the real output or the real command ran:
- a camera change was approved on short segments and merged before the full output was produced; the full render showed pieces outside their shot, and fixing it took three merge rounds (~728k agent tokens).
- a new setup command passed all its tests; its first real run broke every command, and its recommended parallelism ran out of memory on the first full render.
- Cost of the rule: one full real output (minutes), or one real command run. That is far below the cost of one extra review round.

**To drop or relax this rule:** show, in the rounds log (the post-approval defect column), a period of visual or command stages approved without the real run and with zero defects after approval. The user decides. Saving time is not enough reason.

## Small changes go direct (decision 2026-11-16)
The user said the process costs too much time: a rename of mostly markdown took ~2 hours (two Opus agents per round, two rounds, two full-suite runs).
- Renames, docs, configuration and pointers, with no change to product behavior: the orchestrator does them directly, runs the area's tests and shows the result. No worker, no reviewer, no mutants. A behavior change, however small, follows the table above (Medium at least). Touching a protective hook's file name or path does not by itself make the change High.
- The worker + independent reviewer process is for Medium and High as defined in the table (mutants: by the worker at Medium, by the reviewer at High); its heaviest form is for High: changed logic that deletes, moves or protects existing data or evidence, secrets, spending, publishing (new code with no users yet is Medium).
- Codex files (`.codex/`, `.agents/`, `AGENTS.md`) are a fallback for when the user runs out of tokens: keep pointers working, do not spend review time on them.
