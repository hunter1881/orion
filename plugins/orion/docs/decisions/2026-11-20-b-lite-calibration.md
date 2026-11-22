# Decision: adopt the "B-lite" calibration (2026-11-20)

**Decided by:** the maintainer, 2026-11-20, after a measured benchmark.
**Change:** folded into the existing rules (the maintainer preferred that to a separate override file): `rules/risk-levels.md` (High definition, Medium review, one mutant pass, reviewer starts from the worker's table), `rules/agent-efficiency.md` (unattended runs), `skills/orchestrate-stages` (task size), and the worker and reviewer agents, global and in the original project. Roll back from the Drive backup history.

## Why
The full process was too slow for the value it added on small, well-specified work, and the rounds log pointed at where the time goes:
- In 155 rounds of `RONDAS.csv`, workers took ~117 h and ~21 M tokens; reviewers ~18 h and ~5 M tokens.
- Reviews were not the waste: they rejected 26 of 56 deliveries, with real blocking and major findings.
- "High" was triggered for anything that moves files or takes paths, even brand-new code with no users.
- Mutants were run twice (worker and reviewer), and the reviewer re-derived the whole threat model.

## The benchmark (same spec, same hidden exam, isolated sessions, Sonnet orchestrator)
Task: a small CLI that sorts files into DEST/YYYY/MM (copy/move, collisions, dry run, path safety). Material: the benchmark folder (not published) (`HANDOFF.md`, logs, runs). The hidden exam (21 tests) is sealed by hash in the original project.

| Run | Method | Active min | Cost USD (API-equivalent) | Hidden exam | Mutants (neutral tool) | `SRC=""` with `--mode move` |
|---|---|---|---|---|---|---|
| a1 | Superpowers 7.0.2 (skipped its own review) | 1.8 | 0.40 | 21/21 | 91% | safe |
| a2 | Superpowers 7.0.2 (no separate reviewer) | 3 | 0.65 | 21/21 | 86% | **moved the files of the current folder** |
| b1 | Full process (Opus worker and reviewer) | 27 | 6.37 | 21/21 | not measured | safe |
| b2 | Full process (Opus reviewer caught the empty-SRC bug) | ~37 | 5.10 | 21/21 | not measured | safe |
| bl1 | **B-lite** | ~6 | 0.92 | 21/21 | 91% | safe |

Reading:
- On a small, clear spec all methods pass the exam, so the exam has no headroom to separate them.
- The difference showed in a data-loss edge case: an independent reviewer caught it (b2). The one run without a separate reviewer shipped it (a2).
- B-lite kept the independent reviewer at roughly Superpowers' cost and about 5× faster than the full process.

## What B-lite changes
1. High is only for real, irreversible stakes. New code with no users that handles files is Medium, with its safety requirements kept as exit criteria.
2. Tasks of about 15 minutes; one worker for a small project.
3. Mutants run once: the worker at Medium, the reviewer at High.
4. The reviewer starts from the worker's threat table and edge cases, attacks only what is missing, and is time-boxed (about 10 min at Medium, 20 at High). Sonnet at Medium.
5. Slow tests run once, at the end.
6. Minors are fixed by the orchestrator. A second round happens only for blocking or major findings. Red-green stays mandatory for them.
7. In unattended runs, wait in the foreground.

## Limits of the evidence
- One small task, one or two runs per method, Windows only, and no symlink privilege (symlink tests skipped).
- Superpowers was measured in its "shortcut" form: it never loaded `subagent-driven-development`, so its own per-task reviewers did not run. A fair re-run (A3) is pending.
- The blind neutral attack on all five implementations was stopped at the maintainer's request (token budget) after the attack plan; `judge/` and `logs/judge.sh` can resume it.
- The empty-SRC finding came from b2's reviewer, not from a neutral attacker. The result itself was reproduced directly in disposable folders.
- b1 and b2 mutation scores were not measured: their suites fail in the copied folder used by the tool.

## Traps found (keep)
- `claude -p` stops background tasks 10 min after the last turn (`CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0` disables this), and a finished background agent does not wake an orchestrator that ended its turn. Three of four runs of our method stalled this way, which is why rule 7 exists.
- Plugins are registered per project path: a copied project needs `--plugin-dir`.

## Revisit when
- The rounds log shows defects after approval rising in Medium stages that used to be High.
- Or after the A3 rerun and the blind attack finish.

## Amendment 2026-11-21
- Caches and their keys, and concurrency, stay **High even in new code**: their bugs are silent and pass normal tests (audio-key history; Sonnet failed twice on such code).
- A read-only review found 18 inconsistencies. The 2026-11-21 fixes:
  - the reviewer's Medium/High split now lives in `risk-levels.md` (one source);
  - Opus scope in `subagent-models.md`;
  - the unattended-run exception was added to both software-engineer agents;
  - the old-engine retirement wording in the original project (software.md and both software agents).
- Still open: the duplicate-drift rows, `scene-planner` (it needs the current CLI verified first), and `machine-setup` listing a missing CLAUDE.md.

## Benchmark 2 (2026-11-21)
- Setup: harder spec (journal and undo), 2 runs per mode, sealed exam (39 tests), 70 neutral attacks written before the runs, the same simulated approver for both methods.
- Default mode, both methods: they skip their own process; ~3 min and ~US$0.45 each; tie.
- Full mode:
  - Superpowers: 18.7 min and US$3.72 on average.
  - B-lite rated the task High, with Opus worker and reviewer: 47 min and US$10.43.
- An unwritable journal leaves moved files that undo cannot restore. Exam and attacks missed it. It was caught in B-lite full 2/2, Superpowers full 1/2, and default 0/4.
- Open (the maintainer decides):
  - make the process trigger by itself;
  - test an Opus reviewer only at High;
  - state the High trigger for new code that moves the maintainer's existing files.
