# Decision: learn per-command weights from measured CPU use (2026-12-14)

**Status:** step 1 done and kept; step 2 dropped on 2026-12-31 (see "Outcome").
**Decided by:** the maintainer, 2026-12-14.
**Change:** `orion-run` measures the CPU a whole run uses, records it, and (step 2) uses it as the weight of the next run of the same command in `slots` mode.

## Why
Measured 2 to 14 December 2026 in real use, `slots` mode:
- 4,615 runs; 67 % ran exclusive (alone).
- 2,061 of those runs lasted under 10 seconds.
- Agents waited 35.4 hours in total: 17.3 h behind `heavy_commands` matches and 9.4 h behind commands `orion-run` did not recognize.
- The opposite error is worse: on 2026-11-30 a declared weight of one slot hid a process that used 11 cores, and the machine froze (see `2026-11-30-resource-slots.md`). Weights from the command line are guesses; measured use is not.

## What it changes
- Same command means same project plus the exact sanitized command line. No families.
- Heavy-commands matches learn too, because they are the largest part of the waiting.
- Two steps with a checkpoint:
  - Step 1 measures only, with no change in who runs when. Whole-tree CPU seconds per run (Windows: job accounting; POSIX: children rusage) and a command key go into the telemetry line. The key is a hash of project and command; the command text itself is never stored.
  - Checkpoint: after a few days of real use, the orchestrator shows the user the measured numbers and the weights the rule would have given. Step 2 is switched on only with the user's ok.
  - Step 2 reads recent runs of the same key. Planned rule: 1.25 times the highest average cores of the last 5 runs, rounded up; fewer than 2 finished runs stays exclusive; above the budget stays exclusive. The numbers are checked against the step 1 data first.
- Full suite, `-m slow` and `orion-mutate` stay exclusive whatever the history says. `--cpu`, `--ram` and `--exclusive` still override. A `learned_weights` setting can turn it off.

## Options not taken
- Live CPU-load admission, in the style of `make -l`: the research (2026-11-30) found no prior tool that does it across unrelated processes; `make -l` is the nearest, and the load average it reads has a one-minute shortest horizon, too slow for a burst that starts now.
- A simple cap on the number of runs at the same time (for example 2): it ignores that runs differ by a factor of ten in CPU. Kept as the fallback if learning does not work.
- Command families (all pytest runs share one weight): the 11-core process was a pytest run; families would hide exactly that.
- Per-tool weight tweaks: the maintainer required a language-agnostic fix, since any runner can use more cores than it declares.

## Limits of the evidence
- The measurements are from one machine and one user's projects.
- The weight rule is a proposal; its constants have no data behind them until step 1 has run.
- A bursty run (4 s averaging 2 cores) may peak much higher: accepted for short runs.
- On POSIX, descendants orphaned before the end are not counted. On Windows a process that breaks away from the job is not counted.
- A wrong low weight can freeze the machine again: that is the reason for the two steps.

## Outcome (2026-12-31)
Step 2 was dropped by the maintainer after one week of data (24 to 31 December 2026, one machine):
- 98 % of 5,683 runs declared `--cpu`. Only 43 ran exclusive, and only 9 of those had two earlier runs of the same command to learn from.
- The other pending idea, half the budget for unknown commands, was dropped too: 10 such runs in the week.
- 35 of the 60 hours of waits over one minute came with CPU slots free. Memory was the likely cause, but the log did not store it.
- Instead, each telemetry row now stores the wait per cause (`wait_by`), and a run whose declared size was far off prints the measured figure.
