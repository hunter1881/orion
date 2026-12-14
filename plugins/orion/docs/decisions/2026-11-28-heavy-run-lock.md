# Decision: every test run goes through `orion-run`, one heavy run per machine (2026-11-28)

**Decided by:** the maintainer, 2026-11-28, after a machine freeze caused by agents.
**Change:** new command `orion-run` (machine-wide lock, low priority, whole process tree ended) and the hook `heavy_run_gate.py` that denies a test run started without it. `orion-mutate` takes the same lock. Rules updated in the `risk-levels`, `agent-efficiency` and `orchestrate-stages` skills and in the plugin README.

## Why
- On 2026-11-28 three agents (two workers and a reviewer) ran test sets that open browsers at the same time, at normal priority. The machine froze. Two orphaned test processes (a test runner and its browser workers, parent gone) were left running afterwards.
- The root gap: no hook looked at the commands agents run. Every rule about what agents run was text only, and agents do not reliably follow text rules under load.
- The rules already said one heavy run at a time (decision 2026-11-25); nothing enforced it.

## What it changes
- `orion-run [--label] [--wait-max MIN] -- <command>` takes an OS file lock per user and machine, across sessions and worktrees. A second run waits, prints who holds the lock, and starts when it is free. Past `--wait-max` (default 60 minutes) it exits 75.
- The command and its descendants run at below-normal CPU priority. When `orion-run` ends or is killed, the whole tree ends with it (Windows Job Object kill-on-close; process group on POSIX).
- The OS frees the lock when the holder dies, so it never goes stale.
- `heavy_run_gate.py` (PreToolUse on Bash and PowerShell) denies test runners and the project's `heavy_commands` when they are not launched through `orion-run`, and repeats the command with `orion-run --` inserted. A worker that asks for a full suite is denied even through `orion-run`: the orchestrator runs the full suite, once per batch.
- Long runs go to the background (skill `agent-efficiency`).
- `"heavy_run_gate": false` in a project's `.claude/orion.json` turns the gate off for that project.

## Measured
- Review: Opus reviewer, round 1 rejected with two major findings, round 2 approved with minors.
- Full suite run through `orion-run`: 1,476 passed, 7 skipped, about 10 minutes.
- Reviewer's reproduction: three concurrent runs, overlap 0.000 s, no orphans. A killed holder was replaced by the next waiter in 0.69 s.

## Options not taken
Reconstructed from the notes of the time, not a list recorded when the decision was made.

- Keep the rule as text only: that was the state that failed.
- Gate only the full suite: the freeze came from several test sets with browsers at once, not from one full suite.
- A lock per project: the lock is per user and machine on purpose, because the CPU and RAM that froze are machine-wide.

## Limits of the evidence
- Accepted gaps, documented in the README: nested shells (`bash -c`, `cmd /c`) and a runner inside a quoted `"$(...)"` are not parsed by the gate; setting `ORION_HEAVY_LOCK_HELD` to the holder's pid skips the lock; the holder file keeps the first 200 characters of the command line.
- The POSIX paths were unit-tested but never run on a real POSIX machine.
- One incident motivated it; the measured overlap is from a reviewer's synthetic runs, not from a repeat of the original load.

## Revisit when
- Waiting behind the single lock costs more than the freezes it prevents. This happened within a day: small runs queued for 30 to 70 minutes. See `2026-11-30-resource-slots.md`.
