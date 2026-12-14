# Decision: anything that runs in the background is a user setting, off by default (2026-12-02)

**Decided by:** the maintainer, 2026-12-02.
**Change:** the rule applies to every current and future background feature of the plugin (recorders, autostart, anything that keeps running after a session). The first case is the machine recorder: `machine_recorder.py`, `machine_sample.py`, a SessionStart hook, a README section and a Settings table.

## Why
- The 2026-11-28 and 2026-11-30 freezes left nobody able to say what was using the machine, because nothing was measuring. A recorder is useful for that.
- A recorder is also a program the user did not start, running across sessions. Whether to have one belongs to the user of the plugin, not to the plugin.

## What it changes
- Off by default. Only `"machine_recorder": true` (the JSON literal) in the user file `~/.claude/orion.json` turns it on. Any other value, a missing or malformed file means off. A project's `.claude/orion.json` can never turn it on.
- When off, no process, folder or file is created. The hook reads one file and returns.
- No startup entry, no scheduled task, no service. A SessionStart hook starts one detached process per user and machine, at low priority, no matter how many sessions start at once (an OS file lock, freed by the kernel on death).
- It ends by itself: about a minute after the setting is turned off, and 30 minutes after the last Claude Code process is gone, including after a crash. The 30 minutes cover a freeze that happens after the agents end.
- One JSON line per minute: CPU, memory, page file or swap, disks, and the busiest programs. Program names only; never command lines, window titles, paths, users or hosts. Nothing leaves the machine.
- Keeps the 14 newest days that have data. Deletes only its own daily files, counted by file, not by the clock, so a wrong clock cannot wipe the history.
- A new rule for later features: a background feature is documented with its setting, what it stores, where, and how to turn it off.

## Review
- Opus reviewer: round 0 rejected, round 1 approved.
- Full suite: 3,035 passed, 15 skipped.
- Run for real on Windows by the orchestrator.

## Options not taken
Reconstructed from the notes of the time, not a list recorded when the decision was made.

- On by default: contradicts the rule above.
- Autostart with the system (startup entry, scheduled task, service): ruled out by the maintainer; the recorder starts only with a Claude Code session.
- A project file able to turn it on: the setting is machine-wide, so only the user file counts.

## Limits of the evidence
- The Linux and macOS code has tests but was never run on a real system; macOS has no commit or disk figures.
- Programs that live less than one minute count in `cpu_pct` but appear in no top list.
- Whether a Claude Code host puts hooks in a job that refuses breakaway was not verified; if so, the recorder ends with its session and restarts at the next one.
- The cause of the freeze of 2026-12-02 was not proven; the recorder exists to settle such questions next time.
