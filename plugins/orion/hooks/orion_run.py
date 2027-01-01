"""orion-run: run one heavy command at a time on this machine, at low priority, with its whole process tree cleaned up
(standard library only; Python 3.9+; Windows and POSIX).

  orion-run [--label TEXT] [--wait-max MINUTES] [--cpu N] [--ram GB] [--exclusive] -- <command> [args...]

Why: full test suites, browsers and mutation runs started by several agent sessions at once froze a workstation, and a
killed session left test workers and browser drivers behind. This command is the one door for heavy runs:

* Lock (R1-R3). An OS file lock (Windows: msvcrt.locking, POSIX: fcntl.flock) on one file in the user's profile
  (LOCALAPPDATA, or ~/.local/state), never in the temp folder: each agent session has its own temp folder, so a lock there
  would not be shared. The environment variable ORION_HEAVY_LOCK overrides the path (tests). The kernel drops the lock when
  its holder dies, so a killed run never leaves a stale lock. Next to the lock, `<lock>.holder` holds a JSON hint (pid,
  label, start, command) used only for the waiting message; it is never trusted and printed sanitized.
  A waiter polls every few seconds (no busy loop), prints the holder once, and gives up after --wait-max minutes (default
  60) with exit code 75. Two waiters on this lock are not served in order (flock gives no queue), but each holds a
  ticket in the slots queue while it waits, so slots-mode runs stop starting and cannot pass it (_WaitTicket).
* Modes (setting `heavy_run_mode`, see run_slots.py). `serial` (default): the lock above, one run at a time. `slots`:
  runs share a CPU and RAM budget (run_admission.py): a weight is inferred from the command (`--cpu N`, `--ram GB` and
  `--exclusive` override it; they are ignored, with one note, in serial mode); unknown commands and full suites stay
  exclusive. A slots run for `pytest -n auto` gives its child PYTEST_XDIST_AUTO_NUM_WORKERS=<granted cpu>. An exclusive
  slots run also writes the `<lock>.holder` hint, so older versions waiting on the lock name who holds it.
* Telemetry. One JSON line per run is appended to ~/.claude/state/orion-run.jsonl (ts, label, mode, cpu, ram_gb,
  exclusive, wait_s, wait_by, run_s, exit, reason, cpu_s, peak_ram_gb, commit_free_gb, key). `wait_by` splits the wait of
  a slots run into seconds per cause (ram, ram_recent, cpu, queue, lock, admission; see run_admission.py): {} when no
  wait was recorded, null in serial mode and for a nested run. The two memory fields are measured
  only (Windows; null elsewhere or when unreadable) and change nothing in who runs: `peak_ram_gb` is the peak memory of
  the whole job, `commit_free_gb` the system commit headroom when the run starts. `cpu_s` is the whole tree's user + kernel CPU seconds (null when
  not measurable, never 0): Windows counts every process in the Job Object; POSIX counts only descendants that were
  waited for (orphans reparented to init are lost). `key` is the first 16 hex characters of SHA-256 over the resolved
  project folder and the full argv (a hash, so no command text, path or argument is stored). ORION_RUN_HOME replaces the home folder (settings file and telemetry; tests). A write
  error never fails the run.
* Size hint. After a shared slots run that was not nested or interrupted, one `orion-run: note:` line on stderr (size_hint)
  gives the measured figure when the declaration was far off: peak committed memory 1 GB or more above --ram, or (in
  runs of 10 s or more) average cores more than 1 above --cpu, or, on exit 0, a peak 2 GB or more below --ram. It never
  suggests a lower --cpu, always gives both --cpu and --ram, says --exclusive when the cores are above the CPU budget or
  the RAM plus `ram_margin_gb` is above the total RAM, and changes neither stdout nor the exit code.
* Project file. The project's `.claude/orion.json` (heavy_commands, heavy_run_mode) is found by project_lookup:
  CLAUDE_PROJECT_DIR, else the nearest ancestor of the current folder that holds one (never the user's own file in the
  home folder; the walk ends at a `.git` folder or file; a git worktree without its own file uses its main checkout's),
  else the current folder. Settings and project config share it.
* Priority (R4). The command and every descendant run below normal priority: a Windows Job Object priority class
  (members cannot raise it), nice +10 on POSIX. Only CPU priority is lowered; disk I/O and memory are not covered.
* Tree cleanup (R5). Windows: the command is created suspended inside a Job Object with KILL_ON_JOB_CLOSE, so the whole
  tree ends when orion-run ends, however it ends (even TerminateProcess), and a grandchild whose parent already exited is
  still reached. POSIX: the command gets its own process group; on SIGINT, SIGTERM or a normal end the group gets
  SIGTERM, then SIGKILL after a grace period. LIMIT: SIGKILL of orion-run itself cannot run a handler, so on POSIX the
  tree can survive it (Windows has no such limit).
* Exit code (R6): the command's own code (128+signal on POSIX); 75 lock wait exceeded; 127 command not found; 2 invalid
  use or lock file problem; 130 interrupted.
* Nesting: a command started by orion-run (or an orion-mutate run) gets ORION_HEAVY_LOCK_HELD=<holder pid>; a nested
  orion-run or orion-mutate skips the lock only while the lock is really held and either the holder file names that pid
  or the marker file `slots/held-<pid>.lock` (kept locked by a slots run for its life) is locked.

The Job Object and nice code is shared with orion_mutate.py (spawn, kill_tree, close_job, apply_priority).

Accepted risks (out of scope: they need someone acting on purpose on this machine, or are harmless hints):
* A process that sets ORION_HEAVY_LOCK_HELD to the real holder's pid skips the lock while that holder runs.
* The telemetry file holds the sanitized label only (no command line); anyone who can read the profile sees it.
* The holder file keeps up to 200 characters of the command line (sanitized); anyone who can read the profile sees it.
* A waiting orion-run whose parent shell was killed still runs its command once it gets the lock.
* A .cmd or .bat target is started through cmd.exe by Windows itself, so cmd.exe parses its arguments.
"""
import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

LOCK_ENV = 'ORION_HEAVY_LOCK'
HELD_ENV = 'ORION_HEAVY_LOCK_HELD'
HOME_ENV = 'ORION_RUN_HOME'
XDIST_ENV = 'PYTEST_XDIST_AUTO_NUM_WORKERS'
TELEMETRY_FILE = Path('.claude') / 'state' / 'orion-run.jsonl'
PID_TEXT = re.compile(r'[0-9]{1,10}')
DEFAULT_WAIT_MAX_MIN = 60.0
POLL_S = 2.0
EXIT_BUSY = 75
EXIT_USAGE = 2
EXIT_NOT_FOUND = 127
EXIT_INTERRUPTED = 130
TERM_GRACE_S = 5.0
HOLDER_READ_MAX = 4096
HOLDER_FIELD_MAX = 200
BYTES_PER_GB = 1024 ** 3
UNKNOWN_COMMAND_HINT = ('orion-run: note: not a known test runner, so this run takes the whole machine; to let it share, '
                        'declare --cpu N (and --ram GB) before "--".')
# thresholds of the size hint (size_hint): how far the measurement must be from the declaration
HINT_RAM_OVER_GB = 1.0  # peak this much or more above the declared RAM
HINT_RAM_UNDER_GB = 2.0  # peak this much or more below it (successful, long runs only)
HINT_CORES_OVER = 1.0  # average cores more than this above the declared CPU (long runs only)
HINT_MIN_RUN_S = 10.0  # shorter runs do not show their average cores or their real peak
HINT_RAM_STEP_GB = 0.5  # the suggested --ram is the peak rounded up to this

if os.name == 'nt':
    import msvcrt
else:
    import fcntl


class LockError(Exception):
    """The lock file cannot be used; the message says how to fix it."""


class LockTimeout(Exception):
    """--wait-max minutes passed while another run held the lock."""


class Terminated(BaseException):
    """SIGTERM (or Ctrl-Break) reached orion-run; it unwinds like Ctrl-C so the tree is cleaned up."""


# ---------------------------------------------------------------------------------------------- lock

def default_lock_path():
    """One stable file per user, outside the temp folders (each agent session has its own)."""
    if os.name == 'nt':
        base = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')
    else:
        base = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local' / 'state')
    return Path(base) / 'orion' / 'heavy-run.lock'


def lock_path():
    override = os.environ.get(LOCK_ENV)
    return Path(override) if override else default_lock_path()


def holder_path(lock):
    return Path(str(lock) + '.holder')


def _try_lock(fd):
    """True if this descriptor now holds the exclusive lock; False if another process holds it."""
    if os.name == 'nt':
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def sanitize(value, limit=HOLDER_FIELD_MAX):
    """Text safe for a terminal: control characters (escape sequences, newlines) become '?', length is capped."""
    text = value if isinstance(value, str) else str(value) if isinstance(value, (int, float)) else ''
    text = ''.join(c if c.isprintable() else '?' for c in text)
    return text[:limit] + ('...' if len(text) > limit else '')


def read_holder(lock):
    """The holder hint as a dict of safe strings (empty when missing or garbage). A hint only: the lock is the truth."""
    try:
        with open(holder_path(lock), 'rb') as handle:
            data = json.loads(handle.read(HOLDER_READ_MAX).decode('utf-8', 'replace'))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: sanitize(data.get(key)) for key in ('pid', 'label', 'started', 'command')}


def describe_holder(info):
    if not info or not info.get('pid'):
        return 'another heavy run (holder details unavailable)'
    return (f"pid {info['pid']}, label '{info.get('label', '')}', started {info.get('started', '?')}, "
            f"command: {info.get('command', '')}")


def write_holder(lock, label, command_text):
    info = {'pid': os.getpid(), 'label': label, 'started': datetime.now().isoformat(timespec='seconds'),
            'command': command_text}
    try:
        holder_path(lock).write_text(json.dumps(info), encoding='utf-8')
    except OSError:
        pass  # the hint is optional; the lock is what counts


def _marker_locked(lock, claimed):
    """True when the marker file `slots/held-<claimed>.lock` exists and is locked by a live slots run."""
    if not PID_TEXT.fullmatch(claimed):
        return False
    import run_locks
    path = Path(lock).parent / run_locks.SLOTS_DIRNAME / f'held-{claimed}.lock'
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError:
        return False
    try:
        if run_locks.try_exclusive(fd):
            run_locks.unlock(fd)  # nobody holds it: a stale file, or a made-up pid
            return False
        return True
    except (OSError, run_locks.LockError):
        return False
    finally:
        os.close(fd)


def _nested(lock):
    """True when this process runs inside a heavy run that already holds the lock: the parent named itself in HELD_ENV
    and either the holder file names it or its slots marker is locked."""
    claimed = os.environ.get(HELD_ENV)
    return bool(claimed) and (read_holder(lock).get('pid') == claimed or _marker_locked(lock, claimed))


def _nested_in_slots_mode(lock):
    """The nested check before any admission: a marker proves it; the holder file counts only while the lock is held."""
    claimed = os.environ.get(HELD_ENV)
    if not claimed:
        return False
    if _marker_locked(lock, claimed):
        return True
    if read_holder(lock).get('pid') != claimed:
        return False
    try:
        fd = _open_lock(lock)
    except LockError:
        return False
    try:
        return not _try_lock(fd)  # we got it: nobody holds it, the holder file is stale
    finally:
        os.close(fd)


@contextlib.contextmanager
def _slots_marker(lock, stream):
    """For a slots run: create `slots/held-<pid>.lock` and keep it exclusively locked for the body, so a nested
    orion-run can prove its parent is alive. Failure only costs the nesting proof (a note says so)."""
    import run_locks
    path = Path(lock).parent / run_locks.SLOTS_DIRNAME / f'held-{os.getpid()}.lock'
    fd = None
    try:
        fd = run_locks.open_lock_file(path)
        if not run_locks.try_exclusive(fd):
            raise run_locks.LockError(f'{path} is locked by another process')
    except (OSError, run_locks.LockError) as error:
        if fd is not None:
            os.close(fd)
            fd = None
        print(f'orion-run: note: could not create the nesting marker ({error}); a command that starts another orion-run '
              f'may wait for this run.', file=stream, flush=True)
    try:
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError, run_locks.LockError):
                run_locks.unlock(fd)
            os.close(fd)
            with contextlib.suppress(OSError):
                path.unlink()


def _open_lock(lock):
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        return os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as error:
        raise LockError(f'cannot open the heavy-run lock file {lock} ({error.strerror or error}). Fix: make that '
                        f'path writable, or point {LOCK_ENV} to a writable file in your profile folder.') from error


WAIT_TICKET_TIMEOUT_S = 1.0


class _WaitTicket:
    """While heavy_lock waits, an exclusive ticket in the slots queue (run_locks.Ticket) makes slots-mode runs see an
    exclusive head and stop starting new shared runs, so a stream of them cannot starve this waiter (round-1 finding
    M1). Fail-safe: when the slots folder cannot be used the wait goes on exactly as before, with one note; a busy
    admission lock is retried at the next poll. The ticket is dropped once the lock is taken or on any exit."""

    def __init__(self, lock, label, stream, tool):
        self.lock = Path(lock)
        self.directory = None
        self.info = {'exclusive': True, 'label': sanitize(label, 80), 'pid': os.getpid(), 'ram_gb': 0.0}
        self.stream = stream
        self.tool = tool
        self.ticket = None
        self.gave_up = False

    def ensure(self):
        if self.ticket is not None or self.gave_up:
            return
        try:
            import run_locks
        except ImportError as error:
            self._give_up(error)
            return
        self.directory = self.lock.parent / run_locks.SLOTS_DIRNAME
        try:
            self.ticket = run_locks.Ticket.create(self.directory, self.info, timeout=WAIT_TICKET_TIMEOUT_S)
        except run_locks.AdmissionTimeout:
            pass  # another run is deciding: retry at the next poll
        except (OSError, ValueError, run_locks.LockError) as error:
            self._give_up(error)

    def _give_up(self, error):
        self.gave_up = True
        print(f'{self.tool}: note: could not queue in the slots folder {self.directory} ({error}); waiting for the '
              f'heavy-run lock without a place in the queue.', file=self.stream, flush=True)

    def drop(self):
        if self.ticket is not None:
            with contextlib.suppress(Exception):
                self.ticket.close()
            self.ticket = None


@contextlib.contextmanager
def heavy_lock(label, command_text, wait_max_s=DEFAULT_WAIT_MAX_MIN * 60, poll_s=POLL_S, stream=None, tool='orion-run'):
    """Hold the machine-wide heavy-run lock for the body. Waits (printing the holder once to `stream`, default stderr),
    raises LockTimeout after wait_max_s and LockError for an unusable lock file. While held, HELD_ENV names this process
    in os.environ so that children started by the body nest instead of waiting for their own parent."""
    stream = stream if stream is not None else sys.stderr
    lock = lock_path()
    fd = _open_lock(lock)
    deadline = time.monotonic() + wait_max_s
    told = False
    waiting = _WaitTicket(lock, label, stream, tool)
    try:
        while not _try_lock(fd):
            if _nested(lock):
                waiting.drop()
                yield
                return
            waiting.ensure()
            info = read_holder(lock)
            if not told:
                told = True
                print(f'{tool}: waiting for the heavy-run lock held by {describe_holder(info)}. Waiting up to '
                      f'{wait_max_s / 60:g} min; nothing to remove, it frees when that run ends.', file=stream, flush=True)
            if time.monotonic() >= deadline:
                raise LockTimeout(f'{tool}: gave up after {wait_max_s / 60:g} min waiting for the heavy-run lock '
                                  f'held by {describe_holder(info)}. Fix: wait for that run to finish, retry with a '
                                  f'larger --wait-max, or end that process yourself if it is yours and stuck (the lock '
                                  f'frees itself when it exits; never delete the lock file).')
            time.sleep(max(0.0, min(poll_s, deadline - time.monotonic())))
        waiting.drop()
        previous = os.environ.get(HELD_ENV)
        os.environ[HELD_ENV] = str(os.getpid())
        write_holder(lock, label, command_text)
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop(HELD_ENV, None)
            else:
                os.environ[HELD_ENV] = previous
            with contextlib.suppress(OSError):
                holder_path(lock).unlink()  # before the unlock, so a new holder's hint is never deleted
    finally:
        waiting.drop()
        os.close(fd)  # releases the lock


# ---------------------------------------------------------------------------------------------- running the command

def _signal_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except OSError:
        pass


def end_tree(proc, job, graceful):
    """End the command's whole tree. POSIX: SIGTERM to the group first when `graceful`, then SIGKILL. Windows: the job."""
    import orion_mutate as om
    if os.name != 'nt' and graceful:
        _signal_group(proc, signal.SIGTERM)
        deadline = time.monotonic() + TERM_GRACE_S
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
    om.kill_tree(proc, job)


def _install_signal_handlers():
    def handler(signum, frame):
        raise Terminated(signum)
    for name in ('SIGTERM', 'SIGBREAK', 'SIGHUP'):
        if hasattr(signal, name):
            with contextlib.suppress(ValueError, OSError):  # not the main thread, or not supported here
                signal.signal(getattr(signal, name), handler)


def _children_cpu_s():
    """POSIX: user + system CPU seconds of every child this process has waited for so far (None if unreadable)."""
    try:
        import resource
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        return usage.ru_utime + usage.ru_stime
    except Exception:  # noqa: BLE001 - a measurement failure never fails a run
        return None


def read_commit_free_gb():
    """System commit headroom in GB: (CommitLimit - CommitTotal) x PageSize from psapi GetPerformanceInfo
    (PERFORMANCE_INFORMATION, counted in pages). Committing memory raises CommitTotal at once, touched or not. The
    limit can grow with the page file, so this is a reading, not a ceiling. None when not Windows, when the call
    fails or when the values make no sense; it never raises."""
    if os.name != 'nt':
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class PerformanceInformation(ctypes.Structure):
            _fields_ = ([('cb', wintypes.DWORD)]
                        + [(name, ctypes.c_size_t) for name in (
                            'CommitTotal', 'CommitLimit', 'CommitPeak', 'PhysicalTotal', 'PhysicalAvailable',
                            'SystemCache', 'KernelTotal', 'KernelPaged', 'KernelNonpaged', 'PageSize')]
                        + [(name, wintypes.DWORD) for name in ('HandleCount', 'ProcessCount', 'ThreadCount')])

        psapi = ctypes.WinDLL('psapi', use_last_error=True)
        psapi.GetPerformanceInfo.argtypes = [ctypes.POINTER(PerformanceInformation), wintypes.DWORD]
        psapi.GetPerformanceInfo.restype = wintypes.BOOL
        info = PerformanceInformation()
        info.cb = ctypes.sizeof(info)
        if not psapi.GetPerformanceInfo(ctypes.byref(info), info.cb):
            return None
        pages = info.CommitLimit - info.CommitTotal
        if pages < 0 or not info.CommitLimit or not info.PageSize:
            return None
        return pages * info.PageSize / BYTES_PER_GB
    except Exception:  # noqa: BLE001 - a measurement failure never fails a run
        return None


def run_command(argv, child_env=None, usage=None):
    """Run argv at low priority with stdin, stdout and stderr passed through; return its exit code. The whole tree
    is ended on return, error, Ctrl-C and SIGTERM. When `usage` (a dict) is given, usage['cpu_s'] is set on a normal end
    to the tree's user + kernel CPU seconds, or to None when it cannot be measured (no job, failed call, never 0); it is
    left unset when the command was not found or the run was interrupted (the caller reads that as None too).
    usage['peak_ram_gb'] (the job's peak memory) follows the same rules and is None on POSIX;
    usage['commit_free_gb'] is read before the command starts, so an interrupted run keeps it."""
    import orion_mutate as om
    exe = shutil.which(argv[0])
    if exe is None:
        print(f'orion-run: command not found: {sanitize(argv[0])}. Fix: check the spelling and that it is on PATH.',
              file=sys.stderr)
        return EXIT_NOT_FOUND
    om.NOTE_PREFIX = 'orion-run'
    om.apply_priority('low')
    kwargs = {'env': child_env if child_env is not None else dict(os.environ)}
    if os.name != 'nt':
        kwargs.update(om.posix_group_kwargs(om.LOW_PRIORITY))
    _install_signal_handlers()
    before = _children_cpu_s() if os.name != 'nt' else None
    if usage is not None:
        usage['commit_free_gb'] = read_commit_free_gb()
    proc, job = om.spawn([exe, *argv[1:]], kwargs)
    try:
        code = proc.wait()
    except BaseException:
        end_tree(proc, job, graceful=True)
        raise
    else:
        if os.name != 'nt':
            end_tree(proc, job, graceful=True)  # leftovers of the group (workers, drivers) do not outlive the run
            after = _children_cpu_s()
            cpu = after - before if before is not None and after is not None else None
            peak = None
        else:
            cpu = om.job_cpu_seconds(job)  # before close_job: the handle must be open
            peak = om.job_peak_memory_bytes(job)
        if usage is not None:
            usage['cpu_s'] = cpu
            usage['peak_ram_gb'] = peak / BYTES_PER_GB if peak else None
    finally:
        om.close_job(job)
    return code if code >= 0 else 128 - code


# ---------------------------------------------------------------------------------------------- command line

def command_key(command, project):
    """A 16-hex-character key for "this command in this project": SHA-256 over the resolved project folder (case-folded
    on Windows), a NUL, and the real argv words joined by NUL. Only the hash is stored, never the text. It never
    raises: None when the project folder is unknown (`project` None) or any step fails (a key is a hint, never a reason to stop a run)."""
    try:
        if project is None:
            return None
        folder = str(Path(project).resolve())
        if os.name == 'nt':
            folder = folder.casefold()
        data = '\0'.join([folder, *command]).encode('utf-8', 'surrogatepass')
        return hashlib.sha256(data).hexdigest()[:16]
    except Exception:  # noqa: BLE001
        return None


def split_command(argv):
    """(options, command) around the first `--`; command is None when there is none."""
    if '--' not in argv:
        return argv, None
    index = argv.index('--')
    return argv[:index], argv[index + 1:]


USAGE = ('orion-run [--label TEXT] [--wait-max MINUTES] [--cpu N] [--ram GB] [--exclusive] '
         '-- <command> [args...]')
SERIAL_FALLBACK = argparse.Namespace(heavy_run_mode='serial')  # used when the settings cannot be loaded at all


def parse_args(options):
    parser = argparse.ArgumentParser(
        prog='orion-run', usage=USAGE,
        description='Run heavy commands one at a time on this machine (or, in heavy_run_mode "slots", sharing a CPU '
                    'and RAM budget), at low priority, and end the whole process tree when orion-run ends. '
                    'Exit 75: the lock was not free within --wait-max.')
    parser.add_argument('--label', default=None, help='short name shown to a waiting run (default: the command name)')
    parser.add_argument('--wait-max', type=float, default=DEFAULT_WAIT_MAX_MIN, metavar='MINUTES',
                        help=f'minutes to wait for the lock (default {DEFAULT_WAIT_MAX_MIN:g}; 0 = do not wait)')
    parser.add_argument('--cpu', default=None, metavar='N',
                        help='slots mode: CPU slots this run needs (whole number >= 1; default: inferred from the command)')
    parser.add_argument('--ram', default=None, metavar='GB',
                        help='slots mode: RAM this run declares, in GB (default: 0.5 per CPU slot)')
    parser.add_argument('--exclusive', action='store_true',
                        help='slots mode: run alone on the machine, as serial mode does')
    parser.add_argument('--poll', type=float, default=POLL_S, help=argparse.SUPPRESS)
    return parser.parse_args(options)


# ---------------------------------------------------------------------------------------------- telemetry

def telemetry_file():
    home = os.environ.get(HOME_ENV)
    return (Path(home) if home else Path.home()) / TELEMETRY_FILE


TELEMETRY_LOCK_S = 2.0


def write_telemetry(row):
    """Append one JSON line; any failure is ignored (a log must never fail or slow the run much).
    Many runs end at once in slots mode (round-1 finding m5): the whole line goes in ONE os.write on an O_APPEND
    descriptor, under a short exclusive lock on the side file `<telemetry>.lock` (Windows appends are seek + write,
    not atomic across processes). If that lock stays busy for TELEMETRY_LOCK_S the line is written anyway."""
    lock_fd = None
    held = False
    try:
        path = telemetry_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(row, separators=(',', ':')) + '\n').encode('utf-8')
        try:
            import run_locks
            lock_fd = run_locks.open_lock_file(Path(str(path) + '.lock'))
            deadline = time.monotonic() + TELEMETRY_LOCK_S
            while not run_locks.try_exclusive(lock_fd):
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.005)
            else:
                held = True
        except Exception:  # noqa: BLE001 - no lock: still write the line
            pass
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, 'O_BINARY', 0), 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001 - see the docstring
        pass
    finally:
        if lock_fd is not None:
            if held:
                with contextlib.suppress(Exception):
                    run_locks.unlock(lock_fd)
            with contextlib.suppress(OSError):
                os.close(lock_fd)


# ---------------------------------------------------------------------------------------------- the two modes

def project_dir():
    """The project folder: CLAUDE_PROJECT_DIR, else the nearest ancestor of the current folder that holds the project's
    `.claude/orion.json` (never the user's own file), else the current folder. See project_lookup."""
    try:
        import project_lookup
        return project_lookup.find_project_dir()
    except Exception:  # noqa: BLE001 - a lookup failure never stops a run
        return os.environ.get('CLAUDE_PROJECT_DIR') or os.getcwd()


def slots_child_env(weight):
    """The child's environment in slots mode: names this run as the holder and, for every shared pytest run, caps the
    xdist auto worker count at the granted slots (min of a valid caller value and the grant; round-1 finding M2)."""
    env = dict(os.environ)
    env[HELD_ENV] = str(os.getpid())
    if (getattr(weight, 'pytest', False) or weight.xdist_auto) and not weight.exclusive:
        current = env.get(XDIST_ENV, '').strip()
        cap = weight.cpu
        if current.isdigit() and int(current) >= 1:
            cap = min(cap, int(current))
        env[XDIST_ENV] = str(cap)
    return env


def run_serial(command, label, command_text, args, timing):
    with heavy_lock(label, command_text, args.wait_max * 60, args.poll):
        timing['run_start'] = time.monotonic()
        return run_command(command, usage=timing)


def run_slots_mode(command, label, command_text, args, settings, weight, timing):
    lock = lock_path()
    if _nested_in_slots_mode(lock):
        timing['run_start'] = time.monotonic()
        return run_command(command, usage=timing)  # inside a heavy run that holds the machine's resources: counts nothing extra
    import run_slots
    if weight.reason == run_slots.UNKNOWN_COMMAND_REASON:
        print(UNKNOWN_COMMAND_HINT, file=sys.stderr, flush=True)
    sys.modules.setdefault('orion_run', sys.modules[__name__])  # run_admission imports orion_run: one set of exceptions
    import run_admission
    timing['wait_by'] = {}
    with run_admission.acquire_slots(weight, settings, label, args.wait_max * 60, args.poll, sys.stderr,
                                     wait_by=timing['wait_by']):
        timing['run_start'] = time.monotonic()
        with _slots_marker(lock, sys.stderr):
            if weight.exclusive:
                write_holder(lock, label, command_text)  # a hint for older versions waiting on the legacy lock
            try:
                return run_command(command, slots_child_env(weight), timing)
            finally:
                if weight.exclusive:
                    with contextlib.suppress(OSError):
                        holder_path(lock).unlink()  # before the release, so a new holder's hint is never deleted


def total_ram_gb():
    """Total physical RAM in GB, or None when unknown (then nothing is clamped)."""
    try:
        sys.modules.setdefault('orion_run', sys.modules[__name__])  # run_admission imports orion_run
        import run_admission
        return run_admission.read_total_ram_gb()
    except Exception:  # noqa: BLE001 - unknown total: no clamp
        return None


def load_run_settings(project=None):
    """(Settings, project config dict). Notes go to stderr once; a failure here falls back to serial, never a crash.
    `project` is the folder main() already looked up; without it the lookup is done here."""
    try:
        import run_slots
        home = os.environ.get(HOME_ENV)
        if project is None:
            project = project_dir()  # once: the settings and the project config must come from the same folder
        settings = run_slots.load_settings(project, home=home or None, total_ram_gb=total_ram_gb())
        for note in settings.notes:
            print(note, file=sys.stderr)
        project_config = run_slots.read_json_file(Path(project) / run_slots.split_task_gate.SETTINGS)[0]
        return settings, project_config
    except Exception as error:  # noqa: BLE001 - settings must never stop a run
        print(f'orion-run: could not read the settings ({error}); serial mode is used.', file=sys.stderr)
        return SERIAL_FALLBACK, {}


def slots_weight(command, args, settings, project_config):
    """(Weight, None) for slots mode, or (None, the text of the invalid option)."""
    import run_slots
    try:
        cpu = None
        if args.cpu is not None:
            try:
                cpu = int(args.cpu)
            except ValueError:
                raise ValueError(f'--cpu must be a whole number >= 1, not {args.cpu!r}') from None
        ram = None
        if args.ram is not None:
            try:
                ram = float(args.ram)
            except ValueError:
                raise ValueError(f'--ram must be a number of GB >= 0, not {args.ram!r}') from None
            total = total_ram_gb()
            if total is not None and ram > total:
                raise ValueError(f'--ram {ram:g} GB is above the total RAM of this machine ({total:.1f} GB); declare '
                                 f'what the run really uses')
        inferred = run_slots.infer_weight(command, settings, project_config, cwd=os.getcwd())
        return run_slots.apply_overrides(inferred, cpu, ram, args.exclusive, settings), None
    except ValueError as error:
        return None, str(error)


def size_hint(*, cpu, ram_gb, cpu_budget, total_gb, margin_gb, exit_code, run_s, cpu_s, peak_ram_gb):
    """The line to print after a shared run whose declared size was far from what it used, else None. Pure: `cpu` and
    `ram_gb` are the declared (or inferred) weight; a None measurement skips its rule. It never suggests a lower --cpu,
    because an average hides peaks. It always gives both --cpu and --ram (the declared value for the one that was
    right), since either option alone changes the other's default. A pair that would not be shared (cores above the CPU
    budget, or RAM plus `margin_gb` above the total RAM, which is never admitted) is replaced by --exclusive."""
    long_run = run_s >= HINT_MIN_RUN_S
    measured = []
    ram = cores = None
    if peak_ram_gb is not None:
        over = round(peak_ram_gb - ram_gb, 3)  # rounded: 2.4 - 1.4 must count as 1.0
        under = exit_code == 0 and long_run and -over >= HINT_RAM_UNDER_GB
        if over >= HINT_RAM_OVER_GB or under:
            ram = math.ceil(peak_ram_gb / HINT_RAM_STEP_GB) * HINT_RAM_STEP_GB
            measured.append(f'{peak_ram_gb:.1f} GB peak committed memory (declared {ram_gb:g} GB)')
    if cpu_s is not None and long_run:
        average = round(cpu_s / run_s, 3)
        if average - cpu > HINT_CORES_OVER:
            cores = math.ceil(average)
            measured.append(f'{average:.1f} cores on average (declared {cpu})')
    if not measured:
        return None
    cores = cpu if cores is None else cores
    ram = ram_gb if ram is None else ram
    if cores > cpu_budget or (total_gb is not None and ram + margin_gb > total_gb):
        options = '--exclusive (above the CPU budget, or above the total RAM with the margin)'
    else:
        options = f'--cpu {cores} --ram {ram:g}'
    return f'orion-run: note: this run measured {" and ".join(measured)}; next time declare {options}.'


def launch(command, label, command_text, args, settings, weight, timing):
    try:
        if weight is None:
            return run_serial(command, label, command_text, args, timing)
        return run_slots_mode(command, label, command_text, args, settings, weight, timing)
    except LockTimeout as error:
        print(error, file=sys.stderr)
        return EXIT_BUSY
    except LockError as error:
        print(f'orion-run: {error}', file=sys.stderr)
        return EXIT_USAGE
    except (KeyboardInterrupt, Terminated):
        timing['interrupted'] = True
        print('orion-run: interrupted; the command and its tree were ended.', file=sys.stderr)
        return EXIT_INTERRUPTED
    except OSError as error:
        print(f'orion-run: could not start the command ({error}).', file=sys.stderr)
        return EXIT_NOT_FOUND


def main(argv=None):
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    argv = list(sys.argv[1:] if argv is None else argv)
    options, command = split_command(argv)
    args = parse_args(options)
    if not command:
        print(f'orion-run: no command given. Usage: {USAGE}', file=sys.stderr)
        return EXIT_USAGE
    if not math.isfinite(args.wait_max) or args.wait_max < 0 or not math.isfinite(args.poll) or args.poll <= 0:
        print('orion-run: --wait-max must be a number of minutes, 0 or more.', file=sys.stderr)
        return EXIT_USAGE
    label = sanitize(args.label if args.label else Path(command[0]).name, 80)
    command_text = sanitize(' '.join([Path(command[0]).name, *command[1:]]))  # no long interpreter path in the hint
    try:
        project = project_dir()  # the only lookup of a run: settings, project config and the telemetry key share it
    except Exception as error:  # noqa: BLE001 - e.g. a deleted current folder on POSIX
        project = None
        print(f'orion-run: could not read the settings ({error}); serial mode is used.', file=sys.stderr)
        settings, project_config = SERIAL_FALLBACK, {}
    else:
        settings, project_config = load_run_settings(project)
    weight = None
    if settings.heavy_run_mode == 'slots':
        weight, problem = slots_weight(command, args, settings, project_config)
        if problem:
            print(f'orion-run: {problem}', file=sys.stderr)
            return EXIT_USAGE
    else:
        given = [name for name, value in (('--cpu', args.cpu), ('--ram', args.ram), ('--exclusive', args.exclusive or None))
                 if value is not None]
        if given:
            print(f'orion-run: note: {" and ".join(given)} only apply in heavy_run_mode "slots"; ignored in serial mode.',
                  file=sys.stderr)
    timing = {'queued': time.monotonic(), 'run_start': None}
    code = EXIT_USAGE
    key = command_key(command, project)
    try:
        code = launch(command, label, command_text, args, settings, weight, timing)
    finally:
        end, started = time.monotonic(), timing['run_start']
        # None unless the run got that far and the value was readable
        measured = {name: round(value, 3) if isinstance(value, (int, float)) else None
                    for name, value in ((name, timing.get(name))
                                        for name in ('cpu_s', 'peak_ram_gb', 'commit_free_gb'))}
        waited = timing.get('wait_by')  # None in serial mode and for a nested run
        write_telemetry({
            'ts': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'label': label,
            'mode': settings.heavy_run_mode, 'cpu': weight.cpu if weight else None,
            'ram_gb': weight.ram_gb if weight else None, 'exclusive': weight.exclusive if weight else True,
            'wait_s': round((started if started is not None else end) - timing['queued'], 3),
            'wait_by': None if waited is None else {cause: round(seconds, 3) for cause, seconds in waited.items()},
            'run_s': round(end - started, 3) if started is not None else 0.0, 'exit': code,
            'reason': sanitize(weight.reason, 120) if weight else None,
            **measured, 'key': key})
        # only a shared slots run that was not nested (wait_by is set), started and was not interrupted
        if weight and not weight.exclusive and waited is not None and started is not None \
                and not timing.get('interrupted'):
            try:  # after the row: a failing hint loses nothing and never changes the exit code
                hint = size_hint(cpu=weight.cpu, ram_gb=weight.ram_gb, cpu_budget=settings.cpu_slots,
                                 total_gb=total_ram_gb(), margin_gb=settings.ram_margin_gb, exit_code=code,
                                 run_s=end - started,
                                 cpu_s=measured['cpu_s'], peak_ram_gb=measured['peak_ram_gb'])
                if hint:
                    print(hint, file=sys.stderr, flush=True)
            except Exception:  # noqa: BLE001 - see above
                pass
    return code


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I drops the script folder; this one is the plugin's own
    sys.exit(main())
