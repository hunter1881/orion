# Decision: opt-in resource slots for `orion-run` (2026-11-30)

**Decided by:** the maintainer, 2026-11-30, after the single lock proved too slow in real use.
**Change:** new user setting `heavy_run_mode` (`serial` default, `slots` opt-in), with `cpu_slots` and `ram_margin_gb`, and `--cpu`, `--ram`, `--exclusive` options on `orion-run`. Code in `run_slots.py`, `run_locks.py`, `run_admission.py`; documented in the plugin README (Resource slots).

## Why
- The single lock of `2026-11-28-heavy-run-lock.md` made small area runs (1 of 16 cores in use, machine at 31 % CPU) wait 30 to 70 minutes each, measured on 2026-11-29 in a project that uses the plugin. After the update, everything felt slower.
- The user's requirement: the user decides whether to work concurrently or step by step.
- Measured on the finished build: three `--cpu 4` runs of a 3-second command took 3.3 s in `slots` mode and 11.2 s in `serial` mode.

## What it changes
- Default stays `serial`: behavior identical to the single lock.
- In `slots` mode, small runs share a budget; a full suite, `-m slow`, a `heavy_commands` match and any command `orion-run` does not recognize run alone.
- CPU budget: 75 % of the logical CPUs of the current machine (at least 1), derived at every run and never written to a file. A synced user config therefore cannot carry another machine's number; a hand-written value is clamped to this machine.
- RAM rule: a run starts only when available RAM is at least its declared RAM plus 2 GB. Declared RAM defaults to 0.5 GB per slot.
- Weights: `pytest -n K` takes K slots, `pytest` without `-n` takes 1, a targeted vitest, jest, `dotnet test`, playwright, karma, `ng test` or `npm|pnpm|yarn test` takes half the budget. `--cpu`, `--ram`, `--exclusive` override.
- Queue: first in, first out. A later run may start only if the first in line would still fit afterwards (head fairness), so a stream of small runs cannot starve a run that needs the whole machine. Serial-mode runs and `orion-mutate` wait in the same line.
- The lock file is shared by small runs and exclusive for the rest, so old and new versions of `orion-run`, and `serial` and `slots` projects, never overlap.
- A project's `.claude/orion.json` can only tighten: `serial` there wins; `slots` there is ignored.
- Each run appends one telemetry line to `~/.claude/state/orion-run.jsonl`.

## Review
- Opus reviewer: round 0 rejected (starvation of serial runs and `orion-mutate` waiting outside the queue; xdist workers above the granted slots). Round 1 approved with minors.
- Full suite: 1,846 passed, 7 skipped.

## Options not taken
Reconstructed from the notes of the time, not a list recorded when the decision was made.

- Make `slots` the default: not before a measured trial.
- A fixed slot count in the config: it would be tied to one machine.
- A JSON ledger of running processes: crash release becomes manual and process ids are reused.
- An `off` mode: `"heavy_run_gate": false` already covers it.

## Limits of the evidence (known failure)
- The same evening (2026-11-30) the machine froze again in `slots` mode. Four or five targeted pytest runs were admitted at one slot each, because their declared weight came from the command line; one Python process actually used 11 cores. Slots mode was switched off that day.
- The user later confirmed the cause for that project: its tests open one browser per core, and two agents ran them at once (about 32 browsers on 16 threads). The mitigation was to list those test groups in the project's `heavy_commands` so they run alone.
- Lesson: a weight declared from the command line is a guess. Follow-up: `2026-12-14-learned-weights.md`.
- POSIX paths and the macOS RAM reading were not run on a real system. Four boundary tests were left as minors.
