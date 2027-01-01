# orion-run: the test queue and the heavy-run gate

How test runs are queued, weighed and limited on one machine.
Source of truth: `hooks/orion_run.py`, `run_slots.py`, `run_admission.py`, `run_locks.py`, `heavy_run_gate.py`, `project_lookup.py`.

## 1. What it is and why

Several agents on one machine used to start test runs at the same time, at normal priority, and froze it. Runs that died left browsers and test workers behind.

`orion-run` is the one door for heavy runs. It queues them, runs them at low priority, and ends the whole process tree when it ends.
The heavy-run gate is a hook that denies a test run started without it.

| Piece | What it does |
|---|---|
| `orion-run` (in `bin/`, with a `.cmd` shim) | Waits its turn, runs the command at low CPU priority, cleans up the tree, writes one telemetry row |
| `heavy_run_gate.py` (hook) | Denies a test runner started outside `orion-run`, and a worker's full suite even through it |
| `orion-mutate` | Takes the same lock and joins the same queue for its whole run |

How it does it:
- **Lock file:** an OS file lock, per user and machine, across sessions and worktrees. Windows: `%LOCALAPPDATA%\orion\heavy-run.lock`. Elsewhere: `$XDG_STATE_HOME/orion/` or `~/.local/state/orion/`. Never the temp folder, which differs per session. `ORION_HEAVY_LOCK` overrides it.
- **Stale locks:** the OS releases the lock when its holder dies, so a killed run never leaves one behind.
- **Low priority:** below-normal CPU priority for the command and every descendant (a Job Object on Windows, `nice +10` on POSIX).
- **Tree cleanup:** when `orion-run` ends or is killed, the whole tree ends (Windows Job Object kill-on-close; POSIX process group on SIGINT or SIGTERM).
- **No shell:** the command is passed as argv, never through a shell.

## 2. Quick use

```text
orion-run -- pytest tests/test_report.py -x
orion-run -- dotnet test MyApp.Tests --filter Name~Login
orion-run -- npx vitest run src/report.test.ts
orion-run --cpu 1 -- python count_rows.py          # slots mode: a single-core script
orion-run --cpu 2 --ram 2 -- node screenshot.mjs   # slots mode: a script that opens a browser (2 GB is an example, not measured)
orion-run --cpu 4 -- ./my-parallel-tests.sh        # slots mode: a parallel script
orion-run --exclusive --label nightly -- npx playwright test
orion-run --wait-max 120 -- pytest -m slow
```

| Need | How |
|---|---|
| Run a long command in the background | Start the `orion-run` command with the Bash tool's `run_in_background` parameter and end your turn; never `sleep` or poll (skill `orion:agent-efficiency`) |
| Tell the queue the real parallelism | `--cpu N` (slots mode only) |
| Run alone | `--exclusive` (slots mode only) |
| Wait longer or not at all | `--wait-max MINUTES`; default 60, `0` means one try |
| Name the run for the waiting message | `--label TEXT` (default: the command name) |

`orion-run` passes the command's argv straight through; it never uses a shell.

## 3. The flow

```mermaid
flowchart TD
    C[Command typed by a person or agent] --> G{Heavy-run gate<br/>test runner outside orion-run?}
    G -- yes --> D[Denied: reason shows the command<br/>with orion-run inserted]
    G -- no, or already orion-run --> O[orion-run starts]
    O --> M{heavy_run_mode}
    M -- serial --> S[One run at a time<br/>machine-wide lock]
    M -- slots --> W[Weigh the command<br/>CPU slots and RAM, or exclusive]
    S --> Q[Wait in line: first in, first out<br/>head-of-line rule]
    W --> Q
    Q --> P[Run at low priority]
    P --> E[Whole process tree ended]
    E --> T[One telemetry row]
```

Text description: a command first meets the gate; an unwrapped test runner is denied, anything else reaches `orion-run`, which picks serial or slots mode, weighs the run in slots mode, waits in a first-in first-out line, runs at low priority, ends the whole tree, and writes one telemetry row.

## 4. Modes

| Mode | Behavior | Default |
|---|---|---|
| `serial` | One heavy run at a time per user and machine, across sessions and worktrees. A second run waits | Yes |
| `slots` | Small runs share a CPU and RAM budget. Only full suites, slow tests and unknown commands run alone | Opt-in |

**Turn slots on:** put `"heavy_run_mode": "slots"` in the user file `~/.claude/orion.json`.

| Where | What it may set |
|---|---|
| User file `~/.claude/orion.json` (or `$ORION_RUN_HOME/.claude/orion.json`) | `heavy_run_mode`, `cpu_slots`, `ram_margin_gb` |
| Project file `.claude/orion.json` | `heavy_run_mode: "serial"` only; it wins over a user `slots`. A project `slots` or budget key is ignored |

Slots budget rules:
- `cpu_slots` defaults to 75 % of this machine's logical processors, at least 1.
- It is derived at every run and never written to a file, so a synced config cannot carry another machine's number.
- A hand-written `cpu_slots` above this machine's CPU count is clamped, with a note.
- A shared run starts only when available RAM is at least its declared RAM plus `ram_margin_gb`.
- `ram_margin_gb` defaults to 2 and is clamped to the total RAM.
- An exclusive run skips the RAM check: it is alone, so slots never make it wait longer than serial mode.
- An invalid setting falls back to its default with one note on stderr.

Where the project file is found (`project_lookup.py`):
- `CLAUDE_PROJECT_DIR` when set.
- Otherwise the nearest folder above the current one that holds `.claude/orion.json`.
- The user's own file in the home folder is never taken as a project file; the walk stops at home.
- The walk stops at the first folder holding `.git`. A git worktree without its own file uses its main checkout's file.
- With no file found, the current folder is used.

## 5. Weight of a run (slots mode)

In serial mode, every run is alone, and `--cpu`, `--ram` and `--exclusive` are ignored with one note.

| Command | Slots taken |
|---|---|
| `pytest -n K` (read from argv, `PYTEST_ADDOPTS` and the first ini file pytest would use; the last `-n` wins) | K |
| `pytest -n auto` or `-n logical` | Half the budget (the child gets `PYTEST_XDIST_AUTO_NUM_WORKERS` capped at its slots) |
| `pytest` alone or with a target | 1 |
| Targeted `vitest`, `jest`, `karma`, `ng test`, `playwright test`, `dotnet test`, `npm\|pnpm\|yarn\|bun test` | Half the budget (at least 1) |
| `--collect-only`, `--version`, `--help` and other list or help flags on a known runner | 1 |
| Full suite (no test target, or a `heavy_tests` entry), `-m slow` | Exclusive |
| A `heavy_commands` match | Exclusive |
| Any command that is not a known test runner | Exclusive |
| A request above the budget (`pytest -n 32` on a 12-slot budget) | Exclusive |
| An `-n` value or ini `addopts` that cannot be read | Exclusive (safe side) |

RAM declared per run is 0.5 GB per CPU slot unless you override it.

| Override | Effect |
|---|---|
| `--cpu N` | Sets the slots (whole number, at least 1) and clears "exclusive" for that run; above the budget means exclusive |
| `--ram GB` | Declares the RAM of the run; above this machine's total RAM is an error (exit 2) |
| `--exclusive` | Runs alone, whatever the inferred weight |

**Unknown commands.** A command that is not a known test runner takes the whole machine, and `orion-run` says so in one line on stderr. To let it share, declare what it uses:

| The script | Declare |
|---|---|
| Uses one core | `--cpu 1` (RAM: 0.5 GB) |
| Opens a browser | `--cpu 2 --ram <GB>`: take the figure from `peak_ram_gb` of an earlier run of the same command |
| Runs 4 workers in parallel | `--cpu 4`, plus `--ram GB` if they need more than 2 GB together |

Declare what the run really uses: a figure that is too low lets other runs start beside it and can overload the machine (no memory left, or everything slowed down).

### The size note after a run

When a shared run used something far from what it declared, `orion-run` prints one line on stderr when it ends, for example:

```text
orion-run: note: this run measured 1.2 GB peak committed memory (declared 0 GB); next time declare --cpu 1 --ram 1.5.
```

| It prints when | It suggests |
|---|---|
| Peak memory is 1 GB or more above the declared RAM | A higher `--ram` |
| Average cores are more than 1 above the declared slots, in a run of 10 seconds or more | A higher `--cpu` |
| Peak memory is 2 GB or more below the declared RAM, in a run of 10 seconds or more that ended with exit 0 | A lower `--ram` |
| The figure to declare is above the CPU budget, or that RAM plus `ram_margin_gb` is above the total RAM | `--exclusive` |

- It always gives `--cpu` and `--ram` together, because `--cpu` alone resets the RAM to 0.5 GB per slot. The one that was right keeps its declared value.
- It never suggests a lower `--cpu`: the measurement is an average and hides short peaks.
- It describes that run only. The same command with other inputs can need more.
- Exclusive, nested and interrupted runs, and serial mode, never print it. The exit code and the command's stdout do not change.

## 6. Waiting in line

- Waiters are served first in, first out. A waiter keeps a ticket while it waits; the lock proves it is alive.
- The oldest live ticket is the head. The head starts as soon as it fits.
- Head-of-line rule: a later run starts only if it fits and, after it starts, the head would still fit with what is left (slots and RAM).
- An exclusive head blocks every later start. A later exclusive waiter never starts before the head.
- A run that waits prints the holder once, then a status line at most every 30 seconds.
- Serial-mode runs and `orion-mutate` take a ticket too, so a stream of small runs cannot starve them.
- Limit: two serial-mode waiters compete for the plain file lock, which gives no order between them. FIFO is guaranteed among slots-mode runs.
- Old and new versions of `orion-run` never overlap: the lock file is shared by small runs and exclusive for the rest.

## 7. The heavy-run gate

`heavy_run_gate.py` is a PreToolUse hook on Bash and PowerShell, for every session and agent.

| It denies | Example |
|---|---|
| A test runner outside `orion-run` | `pytest`, `python -m pytest`, `uv run pytest`, `dotnet test`, `vitest`, `jest`, `npm test`, `ng test`, `karma`, `playwright test`, `stryker` |
| Also read as runners | `python -m unittest`, `hatch test`, `deno test`, `tox`, `nox`, `coverage run -m <runner>`, `yarn jest`, `uv run -- <runner>`, `poetry run <runner>`; `hatch run test` and `deno task test` count as test scripts |
| The project's `heavy_commands` | Regexes in `.claude/orion.json`, for renders and long scans (for lint and type-check programs such as `ruff`, `mypy` or `tsc`, words with a slash or a file extension are ignored: name the program and its options, for example `\\btsc\\b.*--build`) |
| A worker's full suite, even through `orion-run` | A `software-engineer` agent running a runner with no target, or a `heavy_tests` entry |

The denial text repeats the whole command with `orion-run -- ` inserted where each run starts, and says to run long commands in the background.

What passes:
- Only the command position counts. A mention in `grep`, `echo`, a commit message or `pip install pytest` passes.
- `--help`, `--version` and `--collect-only` pass.
- `tox -l`, `tox list` and `nox -l` only list and pass; `tox -- -l` is a real run.
- Lint, format and type-check tools (`ruff`, `pyright`, `mypy`, `black`, `isort`, `flake8`, `pylint`, `eslint`, `prettier`, `tsc`), directly or through `uv run`, `poetry run`, `python -m` or `npx`, are not test runs. `heavy_commands` still applies to them, but sees only the program and its options, never the files they are given.
- Read-only file tools (`cmp`, `file`, `stat`, `du`, `md5sum`, `tree` and similar) and the shell builtins `cd`, `pushd`, `popd`, `export` and `unset` (PowerShell `Set-Location`) never run their arguments. What follows them after `;`, `&&` or `|`, or inside `$(...)`, is judged on its own.
- The word list of a loop head (`for f in ...`, `select`, `case`, PowerShell `foreach (...)`) is data. The loop body is judged as its own command.
- `round_guard.py red-green ... -- <command>` is judged on `<command>` alone, as if it were typed directly.
- A program held in a variable (`$PY`, `${PY}`, `$env:PY`) followed by `-m <module>` is judged like `python -m <module>`.

Rules of use:
- The orchestrator runs full suites and slow tiers, one at a time. A worker runs only its new tests and the touched area (skill `orion:risk-levels`, Which tests to run).
- Turn the gate off for a project with `"heavy_run_gate": false` in `.claude/orion.json`.
- An invalid `heavy_commands` entry is skipped with a note. Malformed hook input passes.

Known limits of the gate (it reads command text, it does not run a shell):
- Not parsed: nested shells (`bash -c "..."`, `cmd /c "..."`, `pwsh -Command "..."`) and a runner inside a quoted `"$(...)"`.
- Not seen: `make`, `just` (cover them with `heavy_commands`), `Invoke-Expression` or `iex`.
- A variable program with anything but `-m` (`$R check ...`) and a project script given test paths (`python helper.py tests/...`) cannot be told apart from a test run: `heavy_commands` is matched on their whole text.
- Not seen in PowerShell: `$x =pytest`, `[string]$x = pytest`, `$a, $b = pytest`, `${x} = pytest`.
- Misread in PowerShell: `$x=cmd` written without a space, and a bare `{ ... }` argument of a mention (`Write-Host {pytest}`).
- A PowerShell `jest = 1` (a word, then `=`) is a hashtable entry and passes.

## 8. Telemetry

One JSON line per run, appended to `~/.claude/state/orion-run.jsonl` (`$ORION_RUN_HOME` replaces the home folder). A write error never fails the run.

| Field | Meaning |
|---|---|
| `ts` | UTC time the run ended, ISO 8601, seconds |
| `label` | Sanitized label, up to 80 characters |
| `mode` | `serial` or `slots` |
| `cpu` | CPU slots taken; `null` in serial mode |
| `ram_gb` | RAM declared; `null` in serial mode |
| `exclusive` | `true` when the run was alone (always in serial mode) |
| `wait_s` | Seconds in line before the command started |
| `wait_by` | The wait split into seconds per cause, for example `{"ram_recent": 12.1, "queue": 4.0}`; `{}` when it started at once, `null` in serial mode and for a nested run |
| `run_s` | Seconds the command ran; `0` when it never started |
| `exit` | Exit code `orion-run` returned |
| `reason` | Why the weight was chosen, up to 120 characters; `null` in serial mode |
| `cpu_s` | User plus kernel CPU seconds of the whole process tree, rounded to 3 decimals; `null` when it cannot be measured (never `0`) |
| `peak_ram_gb` | Peak memory of the run's whole Job Object (Windows), in GB, rounded to 3 decimals; `null` on POSIX, when it cannot be read, and when the command never started (not found, or the wait in the queue ran out) |
| `commit_free_gb` | System commit headroom (commit limit minus committed memory) when the run started, in GB, rounded to 3 decimals; `null` outside Windows, when it cannot be read, and when the command never started |
| `key` | First 16 hex characters of a SHA-256 over the project folder and the full command; equal commands in one project share a key |

The two memory fields are measured only: they change nothing in who runs when. GB means 1024^3 bytes.

- `peak_ram_gb` is **committed** memory, not memory in use. The probe (`hooks/tests/test_orion_run_memory.py`) showed that 200 MB committed and never touched are counted, so the value can be above the RAM the run really used.
- It is the highest total the whole job held at the same moment (not the largest process, and not an addition of processes that ran one after another); it keeps the peak of processes that already ended, and a nested run is included in the outer one. These are observations of the probe, not promises of the Windows documentation.
- It is `null` when the command was not found, the run was interrupted, there is no Job Object, or the query fails. A process started outside the job is not counted.
- `commit_free_gb` comes from `GetPerformanceInfo`. The commit limit can grow with the page file. A nested run reads its own value.

Causes in `wait_by` (measured only; they change nothing in who runs when):

| Cause | The run waited because |
|---|---|
| `ram` | The free RAM read at that moment was below what it needs (declared RAM plus the margin) |
| `ram_recent` | There was enough free RAM, but part of it is reserved for runs started in the last 30 seconds |
| `cpu` | Not enough CPU slots were free |
| `queue` | It was behind the head of the queue |
| `lock` | The heavy-run lock was held by another run |
| `admission` | Another `orion-run` was deciding at that moment |

The time between two tries goes to the cause of the first one. Each try stops at the first check that fails, in this order: `admission`, `queue` (when the run or the head needs the machine alone), `ram` or `ram_recent`, `lock`, `cpu`, `queue`. So only one cause is stored even when several apply: a run can show `ram` while another run also holds the lock, and the RAM figures are an upper bound. The sum can be a little below `wait_s`: the time of the tries themselves is not counted, nor a delay under 0.05 seconds entering one.

How `cpu_s` is measured:
- Windows: every process that was in the run's Job Object, including those that already ended.
- POSIX: only descendants that were waited for. Orphans reparented to init are lost, so the value can be low. This path has not been run on a real POSIX machine yet.
- `null` when the command was not found, the run was interrupted, or the measurement failed.
- A nested run writes its own row, and the outer run's `cpu_s` already includes it.

`key` is a hash, not the command. Equal commands in one project get the same key, so later runs can be matched with earlier ones. A short, common command could still be guessed from its key.

Privacy rule: the row holds the sanitized label and the hash key only, never the command line, a path or an argument.
Control characters in a label become `?`.

## 9. Exit codes of `orion-run` itself

| Code | Meaning |
|---|---|
| The command's own code | `128` plus the signal number on POSIX |
| 75 | The lock or slots were not free within `--wait-max` |
| 127 | Command not found, or it could not be started |
| 2 | Invalid use (no command after `--`, bad `--wait-max`, `--cpu` or `--ram`), or the lock file cannot be used |
| 130 | Interrupted (Ctrl-C or SIGTERM); the command and its tree were ended |

Most error messages carry a "Fix:" hint.

## 10. Accepted limits

- The holder file keeps the first 200 characters of the command line (sanitized) in the user's profile, for the waiting message.
- Setting `ORION_HEAVY_LOCK_HELD` to the holder's pid skips the lock (nesting). Someone who does this on purpose is out of scope.
- A run nested inside a slots run takes no slots of its own, so it is not counted.
- A child that loses `ORION_HEAVY_LOCK_HELD` and waits for an exclusive run holds the line until its `--wait-max`.
- A waiting `orion-run` whose parent shell was killed still runs its command once it gets the lock.
- `.cmd` and `.bat` targets go through `cmd.exe`, which parses their arguments.
- Only CPU priority is lowered. Disk I/O and memory are not covered.
- On POSIX, a SIGKILL of `orion-run` itself can leave the tree running. On Windows the Job Object ends it.
- The RAM check is skipped where RAM cannot be read (for example macOS); one note says so.
- A wall-clock step can shorten the 30-second window that counts recent admissions, for a moment weakening the RAM check.
- The POSIX code paths are not exercised on Windows.

## 11. Settings of the queue

Keys live in `.claude/orion.json`, in the user file or the project file as shown.

| Key | Lives in | Default | Effect |
|---|---|---|---|
| `heavy_run_mode` | User; a project may only set `"serial"` | `"serial"` | `serial` or `slots` |
| `cpu_slots` | User | 75 % of logical CPUs, at least 1 | CPU budget in slots mode |
| `ram_margin_gb` | User | `2` | Free RAM kept in slots mode |
| `heavy_commands` | Project | none | List of regexes: other heavy commands that must use `orion-run` and run exclusive |
| `heavy_tests` | Project | none | Path fragments or test names that only the orchestrator starts; counted as a full suite |
| `heavy_run_gate` | Project | `true` | `false` lets test runs start without `orion-run` |
| `never_skip_tests` | Project | none | Test sets that always run in the orchestrator's full run; read by the orchestrator, not by a hook |

Environment variables: `ORION_HEAVY_LOCK` (lock file path), `ORION_RUN_HOME` (home folder for the user file and telemetry), `CLAUDE_PROJECT_DIR` (project folder).
