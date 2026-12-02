"""Machine recorder (opt-in): one line per minute with CPU, RAM, page file, disks and the busiest programs.

Why: when a machine freezes nobody knows why, because nothing was measuring. Off by default: only `"machine_recorder": true`
in the USER file `~/.claude/orion.json` turns it on (a project's file is never read here).

  * `machine_recorder.py` (SessionStart hook, every source): when on, it registers this Claude Code session and starts the
    recorder if none runs. Off: it reads the settings file and exits; nothing is created. Prints one line only when it fails.
  * `machine_recorder.py --run`: the recorder loop, started detached by the hook.

Folder `~/.claude/state/orion-machine/` (ORION_RUN_HOME replaces the home folder; tests):
  machine-YYYY-MM-DD.jsonl  the samples, one JSON object per line (fields: machine_sample.py)
  recorder.lock             byte 0 is locked for the whole life of the recorder: the kernel frees it on death, no stale pid file
  sessions.json             the registered sessions, pid AND start time, plus a random mark that changes on every registration
  admission.lock            the short lock (run_locks.admission) under which every decision below is taken

Who starts and who ends, without a gap: the hook registers and looks at recorder.lock under the admission lock; the
recorder takes recorder.lock, and decides to end and releases it, under the same lock. So a start is either seen by the
recorder before it ends (it stays), or happens after the release (the hook finds the lock free and starts a new one). Two
hooks may both start a child; the second child finds the lock taken and exits.

It ends by itself: (a) the setting is no longer on. An editor can leave the file missing or half written for a moment, so
any "off" is read again after CONFIRM_S before it counts; (b) GRACE_S after the last registered session process was seen
running. Any new session restarts the grace. A session is the process in CLAUDE_PID (set by Claude Code in its hooks), or on
older versions the nearest ancestor named claude*. If neither gives a process, the start only renews the grace: the
recorder then ends GRACE_S after that start, it never lives on a guess. A process that cannot be read counts as gone.

Detaching (Windows): no console, its own process group, standard handles on NUL, no inherited handle, and out of the job of
Claude Code when the job allows it. A job that refuses: the recorder stays in it, and dies when that job is closed; the
next session start (also resume, clear or compact) starts a new one. POSIX: a new session (setsid).

Retention: prune(). Links, foreign names and clock jumps are handled there and in open_own(). Names of programs are stored,
never command lines, window titles, paths or users.
"""
import datetime
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the launcher runs with -I: sibling modules are not on the path
import run_slots  # noqa: E402  (run_locks and background_check are imported only when the setting is on: the hook stays cheap)

HOME_ENV = 'ORION_RUN_HOME'
SETTING = 'machine_recorder'
FOLDER = Path('.claude') / 'state' / 'orion-machine'
LOCK_FILE = 'recorder.lock'
SESSIONS_FILE = 'sessions.json'
DAILY = re.compile(r'machine-([0-9]{4}-[0-9]{2}-[0-9]{2})\.jsonl')
KEEP_DAYS = 14
INTERVAL_S = 60.0
GRACE_S = 30 * 60.0
CONFIRM_S = 2.0
HOOK_ADMISSION_S = 5.0  # below the hook timeout in hooks.json
RUN_ADMISSION_S = 30.0
PS_TIMEOUT_S = 5
WINDOWS = os.name == 'nt'
REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: junctions, symbolic links
STILL_ACTIVE = 259


class Session(NamedTuple):
    pid: int
    start: str  # opaque: equal only for the same process (see process_start)


# ---------------------------------------------------------------------------------------------- settings and folder

def home_folder() -> Path:
    return Path(os.environ.get(HOME_ENV) or Path.home())


def enabled(home: Path) -> bool:
    """Only the JSON literal true in the user's file. A missing, unreadable or malformed file is off."""
    try:
        return run_slots.read_json_file(run_slots.user_file(home))[0].get(SETTING) is True
    except Exception:  # for example a file nested too deep for the parser
        return False


def is_plain(info: os.stat_result, kind) -> bool:
    """`info` (from lstat) is of `kind` (stat.S_ISREG or stat.S_ISDIR) and is not a link or a junction."""
    return kind(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & REPARSE_POINT


def check_folder(folder: Path) -> None:
    if not is_plain(os.lstat(folder), stat.S_ISDIR):
        raise OSError(f'{folder.name} is a link or not a folder: remove it and the recorder creates it')


def open_own(path: Path, flags: int) -> int:
    """A non-inheritable descriptor on one of our files, created when missing. Never through a link (it would write into the
    file it points to), nor into a file that has a second name."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if not is_plain(info, stat.S_ISREG) or info.st_nlink > 1:
            raise OSError(f'{path.name} is a link or not a regular file: delete it')
    return os.open(path, flags | os.O_CREAT | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0), 0o600)


# ---------------------------------------------------------------------------------------------- session processes

def _windows_start(pid: int) -> Optional[str]:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        code = wintypes.DWORD()  # an ended process can still be opened while another one holds a handle to it
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != STILL_ACTIVE:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime)
    finally:
        k32.CloseHandle(handle)


def _linux_start(pid: int) -> Optional[str]:
    """Start time (ticks since boot) from /proc/<pid>/stat; the fields are counted after the program name in parentheses.
    The boot id makes the ticks unique across restarts."""
    fields = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8', errors='replace').rpartition(')')[2].split()
    if fields[0] in ('Z', 'X'):  # ended, not yet collected by its parent
        return None
    return Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip() + ':' + fields[19]


def _ps_start(pid: int) -> Optional[str]:
    """macOS and others: `ps` prints the start as a local date, so the time zone is pinned (a changed zone must not look
    like another process)."""
    out = subprocess.run(['ps', '-o', 'stat=,lstart=', '-p', str(pid)], capture_output=True, text=True, check=False,
                         stdin=subprocess.DEVNULL, timeout=PS_TIMEOUT_S,
                         env={**os.environ, 'LC_ALL': 'C', 'TZ': 'UTC0'}).stdout
    state, _, started = out.strip().partition(' ')
    return started.strip() if started and not state.startswith('Z') else None


def process_start(pid: int) -> Optional[str]:
    """What identifies a running process beyond its reusable pid: an opaque text made of its start time. None when it is
    not running or cannot be read."""
    try:
        if WINDOWS:
            return _windows_start(pid)
        return _linux_start(pid) if sys.platform.startswith('linux') else _ps_start(pid)
    except Exception:
        return None


def is_running(session: Session) -> bool:
    return process_start(session.pid) == session.start


def find_session() -> Optional[Session]:
    """The Claude Code process of this hook, or None when it cannot be told."""
    text = os.environ.get('CLAUDE_PID', '')
    pid = int(text) if re.fullmatch(r'[1-9][0-9]{0,8}', text) else None
    start = process_start(pid) if pid else None
    if start is None:  # Claude Code before 2.1.214 does not set it
        import background_check
        pid = background_check.session_pid({p.pid: p for p in background_check.list_processes()}, os.getpid())
        start = process_start(pid) if pid else None
    return Session(pid, start) if start else None


# ---------------------------------------------------------------------------------------------- shared state (under admission)

def read_registry(folder: Path) -> tuple:
    """(sessions, mark). Anything unexpected in the file is ignored. Only under the admission lock."""
    try:
        data, _ = run_slots.read_json_file(folder / SESSIONS_FILE)
    except RecursionError:  # a file nested too deep: treat it as empty, the next register replaces it
        data = {}
    rows = data.get('sessions')
    sessions = [Session(r['pid'], r['start']) for r in (rows if isinstance(rows, list) else [])
                if isinstance(r, dict) and type(r.get('pid')) is int and r['pid'] > 0 and isinstance(r.get('start'), str)]
    return sessions, data.get('mark')


def register(folder: Path, session: Optional[Session]) -> None:
    """Add a session (None: only renew the grace) and drop the ended ones. Only under the admission lock."""
    sessions = [s for s in read_registry(folder)[0] if s != session and is_running(s)]
    if session:
        sessions.append(session)
    raw = json.dumps({'mark': os.urandom(8).hex(), 'sessions': [s._asdict() for s in sessions]}).encode('ascii')
    fd = open_own(folder / SESSIONS_FILE, os.O_RDWR)
    try:
        os.write(fd, raw)
        os.ftruncate(fd, len(raw))
    finally:
        os.close(fd)


def take_lock(folder: Path) -> Optional[int]:
    """The descriptor that holds recorder.lock, or None when a recorder runs. Only under the admission lock."""
    import run_locks
    fd = open_own(folder / LOCK_FILE, os.O_RDWR)
    try:
        if run_locks.try_exclusive(fd):
            return fd
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


def release_lock(fd: int) -> None:
    import run_locks
    try:
        run_locks.unlock(fd)
    except OSError:
        pass  # closing drops it too
    os.close(fd)


# ---------------------------------------------------------------------------------------------- the hook

def recorder_command() -> list:
    """background_check.RECORDER recognizes exactly this form. In a virtual environment on Windows python.exe is only a
    launcher that would stay as a second process: the base interpreter is started instead."""
    base = getattr(sys, '_base_executable', None) if WINDOWS and sys.prefix != sys.base_prefix else None
    return [base or sys.executable, '-I', str(Path(__file__).resolve()), '--run']


def launch(folder: Path) -> None:
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                   cwd=str(folder))  # never the plugin folder: that would block its update on Windows
    if not WINDOWS:
        subprocess.Popen(recorder_command(), start_new_session=True, **options)
        return
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.BELOW_NORMAL_PRIORITY_CLASS
    try:
        subprocess.Popen(recorder_command(), creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
    except OSError:  # the job of this hook does not allow breaking away: stay in it
        subprocess.Popen(recorder_command(), creationflags=flags, **options)


def hook() -> int:
    """SessionStart. Never fails the session; the payload on stdin is not needed."""
    try:
        home = home_folder()
        if not enabled(home):
            return 0
        import run_locks
        folder = home / FOLDER
        os.makedirs(folder, mode=0o700, exist_ok=True)
        check_folder(folder)
        session = find_session()
        try:
            with run_locks.admission(folder, timeout=HOOK_ADMISSION_S):
                register(folder, session)
                free = take_lock(folder)
                if free is not None:
                    release_lock(free)
        except run_locks.AdmissionTimeout:  # not a fault to fix: a recorder or another hook holds it for a moment
            print('Orion machine recorder: its folder is busy right now; it will be tried again at the next session start. '
                  'Nothing to do.')
            return 0
        if free is not None:
            launch(folder)
    except Exception as error:
        detail = str(error).encode('ascii', 'replace').decode('ascii')
        print(f'Orion machine recorder: not started ({type(error).__name__}: {detail}). Fix: make ~/{FOLDER.as_posix()} a '
              f'writable folder, or remove "{SETTING}" from ~/.claude/orion.json.')
    return 0


# ---------------------------------------------------------------------------------------------- the recorder

def append_row(folder: Path, row: dict, day: datetime.date) -> None:
    """One line, flushed to the disk: the last minutes before a hard reset are the ones that matter."""
    raw = json.dumps(row, separators=(',', ':')).encode('ascii') + b'\n'
    fd = open_own(folder / f'machine-{day.isoformat()}.jsonl', os.O_RDWR | os.O_APPEND)
    try:
        size = os.lseek(fd, 0, os.SEEK_END)
        if size:
            os.lseek(fd, size - 1, os.SEEK_SET)
            if os.read(fd, 1) != b'\n':  # a line cut by a full disk or a reset: do not glue this one to it
                raw = b'\n' + raw
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)


def prune(folder: Path, today: datetime.date) -> None:
    """Keep the KEEP_DAYS newest daily files dated up to today and delete the older ones. Counting files instead of
    subtracting from the clock means that a clock that jumps ahead costs at most one old file per day it stays wrong, and
    one that jumps back costs none: files dated after today are neither counted nor deleted.
    Only regular files directly in the folder whose whole name is machine-<valid date>.jsonl."""
    check_folder(folder)
    dated = []
    with os.scandir(folder) as entries:
        for entry in entries:
            match = DAILY.fullmatch(entry.name)
            if not match:
                continue
            try:
                day = datetime.date.fromisoformat(match.group(1))
                if day <= today and is_plain(os.lstat(entry.path), stat.S_ISREG):
                    dated.append((day, entry.path))
            except (ValueError, OSError):  # not a date, or just gone
                continue
    for _, path in sorted(dated)[:-KEEP_DAYS]:
        try:
            os.unlink(path)
        except OSError:
            continue  # open in another program: tried again the next day


class Recorder:
    """The loop. The sampler, the clock and the times are arguments for the tests only; they are not settings."""

    def __init__(self, home: Path, sampler, interval_s=INTERVAL_S, grace_s=GRACE_S, confirm_s=CONFIRM_S,
                 clock=time.monotonic, sleep=time.sleep):
        self.home, self.folder, self.sampler = home, home / FOLDER, sampler
        self.interval_s, self.grace_s, self.confirm_s = interval_s, grace_s, confirm_s
        self.clock, self.sleep = clock, sleep
        self.lock = None
        self.mark = None
        self.last_seen = None  # monotonic time at which a session was last seen running or registered
        self.state = None
        self.pruned_on = None

    def run(self) -> bool:
        """Record until it must end. False when another recorder already runs."""
        import run_locks
        check_folder(self.folder)
        with run_locks.admission(self.folder, timeout=RUN_ADMISSION_S):
            self.lock = take_lock(self.folder)
        if self.lock is None:
            return False
        self.last_seen = self.clock()
        try:
            while not self.finished():
                began = self.clock()
                self.record()
                self.sleep(max(self.interval_s - (self.clock() - began), self.interval_s / 10))
        finally:
            if self.lock is not None:
                release_lock(self.lock)
        return True

    def finished(self) -> bool:
        """True when the recorder must end; its lock is then already released, inside the admission lock."""
        import run_locks
        if not self.owns_lock_file():
            return True
        off = not enabled(self.home)
        if off:
            self.sleep(self.confirm_s)
            off = not enabled(self.home)  # the second look, before the admission lock: a stuck lock must not skip it
        try:
            with run_locks.admission(self.folder, timeout=RUN_ADMISSION_S):
                off = off and not enabled(self.home)
                sessions, mark = read_registry(self.folder)
                if mark != self.mark or any(is_running(s) for s in sessions):
                    self.mark, self.last_seen = mark, self.clock()
                end = off or self.clock() - self.last_seen >= self.grace_s
                if end:
                    fd, self.lock = self.lock, None
                    release_lock(fd)
                return end
        except Exception:  # the admission lock cannot be used: nobody can be asked, but the recorder must still end
            return off or self.clock() - self.last_seen >= self.grace_s

    def owns_lock_file(self) -> bool:
        """POSIX lets the user delete the folder under a running recorder; a new one would then lock another file. (Windows
        refuses to delete a file that is open this way.)"""
        if WINDOWS:
            return True
        try:
            return os.path.samestat(os.fstat(self.lock), os.stat(self.folder / LOCK_FILE))
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def record(self) -> None:
        """One sample. A failure (full disk, file held by another program) loses that line, never the recorder."""
        today = datetime.date.today()
        try:
            row, self.state = self.sampler(self.state)
            append_row(self.folder, row, today)
        except Exception:
            pass
        if self.pruned_on != today:
            self.pruned_on = today
            try:
                prune(self.folder, today)
            except Exception:
                pass


def run() -> int:
    home = home_folder()
    if not enabled(home):
        print(f'The machine recorder is off. Set "{SETTING}": true in {run_slots.user_file(home)}.', file=sys.stderr)
        return 1
    import machine_sample
    if not WINDOWS:
        os.nice(10)
    os.makedirs(home / FOLDER, mode=0o700, exist_ok=True)
    if not Recorder(home, machine_sample.sample).run():
        print('A machine recorder is already running.', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(run() if sys.argv[1:] == ['--run'] else hook())
