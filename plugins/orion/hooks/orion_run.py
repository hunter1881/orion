"""orion-run: run one heavy command at a time on this machine, at low priority, with its whole process tree cleaned up
(standard library only; Python 3.9+; Windows and POSIX).

  orion-run [--label TEXT] [--wait-max MINUTES] -- <command> [args...]

Why: full test suites, browsers and mutation runs started by several agent sessions at once froze a workstation, and a
killed session left test workers and browser drivers behind. This command is the one door for heavy runs:

* Lock (R1-R3). An OS file lock (Windows: msvcrt.locking, POSIX: fcntl.flock) on one file in the user's profile
  (LOCALAPPDATA, or ~/.local/state), never in the temp folder: each agent session has its own temp folder, so a lock there
  would not be shared. The environment variable ORION_HEAVY_LOCK overrides the path (tests). The kernel drops the lock when
  its holder dies, so a killed run never leaves a stale lock. Next to the lock, `<lock>.holder` holds a JSON hint (pid,
  label, start, command) used only for the waiting message; it is never trusted and printed sanitized.
  A waiter polls every few seconds (no busy loop), prints the holder once, and gives up after --wait-max minutes (default
  60) with exit code 75. Waiters are not served in order (flock gives no queue).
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
  orion-run or orion-mutate skips the lock only while the holder file names that pid and the lock is really held.

The Job Object and nice code is shared with orion_mutate.py (spawn, kill_tree, close_job, apply_priority).

Accepted risks (out of scope: they need someone acting on purpose on this machine, or are harmless hints):
* A process that sets ORION_HEAVY_LOCK_HELD to the real holder's pid skips the lock while that holder runs.
* The holder file keeps up to 200 characters of the command line (sanitized); anyone who can read the profile sees it.
* A waiting orion-run whose parent shell was killed still runs its command once it gets the lock.
* A .cmd or .bat target is started through cmd.exe by Windows itself, so cmd.exe parses its arguments.
"""
import argparse
import contextlib
import json
import math
import os
import shutil
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

LOCK_ENV = 'ORION_HEAVY_LOCK'
HELD_ENV = 'ORION_HEAVY_LOCK_HELD'
DEFAULT_WAIT_MAX_MIN = 60.0
POLL_S = 2.0
EXIT_BUSY = 75
EXIT_USAGE = 2
EXIT_NOT_FOUND = 127
EXIT_INTERRUPTED = 130
TERM_GRACE_S = 5.0
HOLDER_READ_MAX = 4096
HOLDER_FIELD_MAX = 200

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


def _nested(lock):
    """True when this process runs inside a heavy run that already holds the lock (the parent named itself in HELD_ENV)."""
    claimed = os.environ.get(HELD_ENV)
    return bool(claimed) and read_holder(lock).get('pid') == claimed


def _open_lock(lock):
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        return os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as error:
        raise LockError(f'cannot open the heavy-run lock file {lock} ({error.strerror or error}). Fix: make that '
                        f'path writable, or point {LOCK_ENV} to a writable file in your profile folder.') from error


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
    try:
        while not _try_lock(fd):
            if _nested(lock):
                yield
                return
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


def run_command(argv, child_env=None):
    """Run argv at low priority with stdin, stdout and stderr passed through; return its exit code. The whole tree
    is ended on return, error, Ctrl-C and SIGTERM."""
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
    proc, job = om.spawn([exe, *argv[1:]], kwargs)
    try:
        code = proc.wait()
    except BaseException:
        end_tree(proc, job, graceful=True)
        raise
    else:
        if os.name != 'nt':
            end_tree(proc, job, graceful=True)  # leftovers of the group (workers, drivers) do not outlive the run
    finally:
        om.close_job(job)
    return code if code >= 0 else 128 - code


# ---------------------------------------------------------------------------------------------- command line

def split_command(argv):
    """(options, command) around the first `--`; command is None when there is none."""
    if '--' not in argv:
        return argv, None
    index = argv.index('--')
    return argv[:index], argv[index + 1:]


def parse_args(options):
    parser = argparse.ArgumentParser(
        prog='orion-run', usage='orion-run [--label TEXT] [--wait-max MINUTES] -- <command> [args...]',
        description='Run one heavy command at a time on this machine, at low priority, and end its whole process '
                    'tree when orion-run ends. Exit 75: the lock was not free within --wait-max.')
    parser.add_argument('--label', default=None, help='short name shown to a waiting run (default: the command name)')
    parser.add_argument('--wait-max', type=float, default=DEFAULT_WAIT_MAX_MIN, metavar='MINUTES',
                        help=f'minutes to wait for the lock (default {DEFAULT_WAIT_MAX_MIN:g}; 0 = do not wait)')
    parser.add_argument('--poll', type=float, default=POLL_S, help=argparse.SUPPRESS)
    return parser.parse_args(options)


def main(argv=None):
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    argv = list(sys.argv[1:] if argv is None else argv)
    options, command = split_command(argv)
    args = parse_args(options)
    if not command:
        print('orion-run: no command given. Usage: orion-run [--label TEXT] [--wait-max MINUTES] -- <command> [args...]',
              file=sys.stderr)
        return EXIT_USAGE
    if not math.isfinite(args.wait_max) or args.wait_max < 0 or not math.isfinite(args.poll) or args.poll <= 0:
        print('orion-run: --wait-max must be a number of minutes, 0 or more.', file=sys.stderr)
        return EXIT_USAGE
    label = sanitize(args.label if args.label else Path(command[0]).name, 80)
    command_text = sanitize(' '.join([Path(command[0]).name, *command[1:]]))  # no long interpreter path in the hint
    try:
        with heavy_lock(label, command_text, args.wait_max * 60, args.poll):
            return run_command(command)
    except LockTimeout as error:
        print(error, file=sys.stderr)
        return EXIT_BUSY
    except LockError as error:
        print(f'orion-run: {error}', file=sys.stderr)
        return EXIT_USAGE
    except (KeyboardInterrupt, Terminated):
        print('orion-run: interrupted; the command and its tree were ended.', file=sys.stderr)
        return EXIT_INTERRUPTED
    except OSError as error:
        print(f'orion-run: could not start the command ({error}).', file=sys.stderr)
        return EXIT_NOT_FOUND


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I drops the script folder; this one is the plugin's own
    sys.exit(main())
