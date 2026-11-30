"""Lock primitives for orion-run resource slots (standard library only; Python 3.9+; Windows and POSIX).

Nothing here waits for long or decides who may run; the admission rules (FIFO head, backfill, RAM) build on these pieces.

* Legacy lock in two modes. The heavy-run lock file of orion_run.py (lock_path(), byte 0 at offset 0) becomes a
  readers-writer lock. `try_exclusive(fd)` is the call orion_run makes today (Windows msvcrt.locking LK_NBLCK on 1 byte
  at offset 0, POSIX fcntl.flock LOCK_EX|LOCK_NB), so an older orion-run or orion-mutate and a new exclusive run exclude
  each other exactly as before. `try_shared(fd)` takes the same byte shared (Windows LockFileEx without
  LOCKFILE_EXCLUSIVE_LOCK, with LOCKFILE_FAIL_IMMEDIATELY; POSIX flock LOCK_SH|LOCK_NB): shared holders coexist, and any
  shared holder keeps every exclusive one out, and the reverse.
* Slot set. Files slot-00 .. slot-NN in the slots folder; a run takes k of them all-or-nothing with non-blocking tries in
  ascending order and releases what it took on a miss (no waiting while holding, one fixed order: no deadlock). Files
  with an index >= count are ignored, so lowering the budget never strands a run.
* Tickets. Each waiter creates its own ticket file and keeps it locked for its life; the lock proves the waiter is alive.
  The name carries a sequence number allocated under the short admission lock (counter kept in admission.lock after the
  locked byte, and never below the highest ticket on disk). live_tickets() lists tickets in sequence order, never by
  clock time; a ticket that the reader can lock is dead and is removed.
* Every descriptor is opened by os.open, so it is non-inheritable (PEP 446): a child started by the run cannot keep a
  slot, a ticket or the shared lock alive after the run dies. The kernel drops every lock when its holder dies.

Folder: `slots/` next to the legacy lock (same parent folder, so ORION_HEAVY_LOCK moves it too, for tests); created with
mode 0o700 (POSIX; on Windows the profile folder ACL already limits it to the user).

Threat table (skill orion:threat-analysis; scope: agent or user mistakes and planted files, not a local attacker):

| Input | Who controls it | Worst value | Threat | Defense | Test |
|---|---|---|---|---|---|
| ORION_HEAVY_LOCK, LOCALAPPDATA, XDG_STATE_HOME | user, agent | a path other runs do not use | DoS of the guarantee (two "exclusive" runs on different files) | same derivation as orion_run.lock_path(); a test asserts both give the same file; tests only, as in orion_run (accepted) | test_lock_path_matches_orion_run |
| Legacy lock file | older orion-run/orion-mutate | held exclusive by msvcrt/flock | Tampering of exclusion (shared run overlaps old exclusive run) | same file, same byte, same primitive for exclusive; shared uses the OS readers-writer lock on that byte | test_fact1..4 (real subprocesses, one using orion_run's own code) |
| Slot count from settings | user config (clamped by run_slots) | 0, negative, bool, huge | DoS (no slot ever free) or crash | ValueError for count < 1 or non-int; k outside 1..count is a ValueError | test_slotset_rejects_bad_counts |
| Planted files in slots/ (slot-99, ticket-* garbage, a folder named like a ticket, a symlink) | downloaded content, a mistake | `ticket-999999999999.lock` never locked; dir named ticket-...; slot-07 with count 4 | DoS (FIFO blocked, slot stranded), Tampering (writing through a link) | stale slot indexes ignored; a ticket counts as live only while its lock is held by someone else; unopenable entries are skipped, never removed unless proven dead; O_NOFOLLOW on POSIX; slot and ticket files of others are never written | test_planted_*, test_slot_file_content_untouched |
| Ticket info payload | the waiter that wrote it | > 4096 bytes, not JSON, not an object | DoS of the reader | read capped at 4096 bytes, any parse problem gives {} | test_ticket_info_garbage_is_empty |
| Counter after the admission byte | any run under the lock | garbage, or lower than tickets on disk | wrong FIFO order | seq = max(counter, highest ticket on disk) + 1, garbage counts as 0 | test_ticket_sequence_survives_garbage_counter |
| Highest ticket number (round-1 m3) | a planted entry, a stuck process | folder `ticket-999999999999.lock`; a live ticket at that number; a 13-digit name | DoS (new tickets with more than 12 digits were invisible: FIFO off) | names match 12 or more digits; only regular files count for the next number; a dead one past the limit is cleaned; a live one past it gives LockError with a fix (fail closed) | test_m3_* |
| Nesting markers held-<pid>.lock | killed slots runs, planted files | stale unlocked marker; a marker between creation and lock | DoS (stale files pile up) or a false 'not nested' | sweep_markers() inside admission removes a regular marker it can lock and that is older than MARKER_MIN_AGE_S; locked, young, odd entries stay | test_sweep_* |
| Process death (TerminateProcess, SIGKILL) | the OS, the user | holder killed while holding slots, shared lock or ticket | DoS (stale reservation) | kernel-owned locks, no PID ledger; dead tickets removed on the next read | test_killed_* |
| Descriptor inheritance | child processes of the run | child with close_fds=False outlives the run | DoS (child keeps a slot) | os.open default non-inheritable; asserted | test_fds_are_not_inheritable, test_child_cannot_keep_a_slot |
| Unexpected lock errors (EBADF, other winerror) | the OS | an error that is not "busy" | silent overlap if read as success, endless wait if read as busy | raised as LockError with a fix hint (fail closed) | test_posix_* (mocked), test_unexpected_windows_error_raises |

Untested here: the POSIX branches run only under mocks on this machine (no POSIX Python); the flock behaviour itself
(shared/exclusive conflict, release on death) is the documented flock(2) contract and is not measured.
"""
import contextlib
import errno
import json
import os
import re
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

LOCK_ENV = 'ORION_HEAVY_LOCK'
SLOTS_DIRNAME = 'slots'
ADMISSION_FILE = 'admission.lock'
TICKET_RE = re.compile(r'ticket-(\d{12,})\.lock')  # 12 digits are written; longer names still count (fail safe)
SEQ_WIDTH = 12
SEQ_LIMIT = 10 ** SEQ_WIDTH
MARKER_RE = re.compile(r'held-(\d+)\.lock')
MARKER_MIN_AGE_S = 10.0  # a marker younger than this may be between its creation and its lock: never swept
COUNTER_OFFSET = 1  # the counter lives after the locked byte of admission.lock
COUNTER_WIDTH = 20
INFO_OFFSET = 1  # ticket info lives after the locked byte (Windows byte-range locks block reads of the locked range)
INFO_READ_MAX = 4096
ADMISSION_TIMEOUT_S = 10.0
ADMISSION_POLL_S = 0.02

_WINDOWS = os.name == 'nt'
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)

if _WINDOWS:
    import ctypes
    import msvcrt
    from ctypes import wintypes
else:
    import fcntl

LOCKFILE_FAIL_IMMEDIATELY = 0x1
LOCKFILE_EXCLUSIVE_LOCK = 0x2
ERROR_LOCK_VIOLATION = 33
ERROR_NOT_LOCKED = 158
_MSVCRT_BUSY = (errno.EACCES, errno.EDEADLK)
_FLOCK_BUSY = (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES)

_ADMISSIONS = {}  # normalized folder -> _Admission held by this process
_OWN_TICKETS = {}  # normalized ticket path -> info, tickets created by this process and not yet closed


class LockError(Exception):
    """A lock file cannot be used; the message says how to fix it."""


class AdmissionTimeout(Exception):
    """The admission lock stayed busy for the whole timeout."""


# ---------------------------------------------------------------------------------------------- paths

def default_lock_path():
    """Same derivation as orion_run.default_lock_path (a test keeps them equal)."""
    if os.name == 'nt':
        base = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')
    else:
        base = os.environ.get('XDG_STATE_HOME') or str(Path.home() / '.local' / 'state')
    return Path(base) / 'orion' / 'heavy-run.lock'


def lock_path():
    override = os.environ.get(LOCK_ENV)
    return Path(override) if override else default_lock_path()


def slots_dir():
    """The folder of slot files, tickets and admission.lock: `slots/` next to the legacy lock."""
    return lock_path().parent / SLOTS_DIRNAME


def ensure_dir(directory):
    try:
        os.makedirs(str(directory), mode=0o700, exist_ok=True)
    except OSError as error:
        raise LockError(f'cannot create the slots folder {directory} ({error.strerror or error}). Fix: make the folder '
                        f'of the heavy-run lock writable, or point {LOCK_ENV} to a writable file in your profile '
                        f'folder.') from error


def open_lock_file(path, create=True):
    """A read-write, non-inheritable descriptor on `path` (created 0o600 when `create`); parent folders are created."""
    flags = os.O_RDWR | _NOFOLLOW | (os.O_CREAT if create else 0)
    try:
        if create:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        return os.open(str(path), flags, 0o600)
    except OSError as error:
        raise LockError(f'cannot open the lock file {path} ({error.strerror or error}). Fix: make that path a '
                        f'writable regular file (not a link), or point {LOCK_ENV} to a writable file in your '
                        f'profile folder.') from error


def _key(path):
    return os.path.normcase(os.path.abspath(str(path)))


# ---------------------------------------------------------------------------------------------- byte-0 lock

if _WINDOWS:
    class _Overlapped(ctypes.Structure):
        # OVERLAPPED with the Offset/OffsetHigh arm of its union (same size as the PVOID arm).
        _fields_ = [('Internal', ctypes.c_size_t), ('InternalHigh', ctypes.c_size_t),
                    ('Offset', wintypes.DWORD), ('OffsetHigh', wintypes.DWORD), ('hEvent', wintypes.HANDLE)]

    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _kernel32.LockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.POINTER(_Overlapped)]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                       ctypes.POINTER(_Overlapped)]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL


def _lock_error(what, detail):
    return LockError(f'{what} failed with an unexpected error ({detail}). Fix: check that the lock folder is on a local '
                     f'disk of this machine (not a network drive) and writable; never delete a lock file a run holds.')


def _flock(fd, operation):
    try:
        fcntl.flock(fd, operation | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in _FLOCK_BUSY:
            return False
        raise _lock_error('flock', error) from error
    return True


def try_exclusive(fd):
    """True if `fd` now holds byte 0 exclusively; False if another holder (shared or exclusive) has it.
    Windows: msvcrt.locking(LK_NBLCK, 1) at offset 0, the exact call of orion_run; POSIX: flock LOCK_EX|LOCK_NB."""
    if not _WINDOWS:
        return _flock(fd, fcntl.LOCK_EX)
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as error:
        if error.errno in _MSVCRT_BUSY:
            return False
        raise _lock_error('msvcrt.locking', error) from error
    return True


def try_shared(fd):
    """True if `fd` now holds byte 0 shared; False if an exclusive holder has it.
    Windows: LockFileEx(FAIL_IMMEDIATELY, no EXCLUSIVE flag, 1 byte at Offset 0); POSIX: flock LOCK_SH|LOCK_NB."""
    if not _WINDOWS:
        return _flock(fd, fcntl.LOCK_SH)
    overlapped = _Overlapped()  # zeroed: Offset = OffsetHigh = 0
    if _kernel32.LockFileEx(msvcrt.get_osfhandle(fd), LOCKFILE_FAIL_IMMEDIATELY, 0, 1, 0, ctypes.byref(overlapped)):
        return True
    code = ctypes.get_last_error()
    if code == ERROR_LOCK_VIOLATION:
        return False
    raise _lock_error('LockFileEx', f'winerror {code}')


def unlock(fd, shared=False):
    """Drop the byte-0 lock that `fd` holds in the given mode. Closing the descriptor drops it too; this is the
    explicit release Windows recommends (lock release at close or exit is asynchronous there)."""
    if not _WINDOWS:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    if not shared:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    if not _kernel32.UnlockFileEx(msvcrt.get_osfhandle(fd), 0, 1, 0, ctypes.byref(_Overlapped())):
        code = ctypes.get_last_error()
        if code != ERROR_NOT_LOCKED:
            raise _lock_error('UnlockFileEx', f'winerror {code}')


def _close(fd, shared=False):
    """Unlock (best effort) and close; the close releases the lock whatever happened to the unlock."""
    with contextlib.suppress(OSError, LockError):
        unlock(fd, shared)
    with contextlib.suppress(OSError):
        os.close(fd)


# ---------------------------------------------------------------------------------------------- slots

class SlotSet:
    """CPU slots slot-00 .. slot-<count-1> in `directory`. try_take(k) is all-or-nothing and never blocks."""

    def __init__(self, directory, count):
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError(f'slot count must be an int >= 1, got {count!r}')
        self.directory = Path(directory)
        self.count = count
        self.held = []
        self._fds = {}  # index -> descriptor, opened once per run and kept until release()

    def path(self, index):
        return self.directory / f'slot-{index:02d}'

    def _fd(self, index):
        fd = self._fds.get(index)
        if fd is None:
            fd = self._fds[index] = open_lock_file(self.path(index))
        return fd

    def try_take(self, k):
        """The k slot indexes now held (ascending), or None when fewer than k are free; on None nothing is held."""
        if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= self.count:
            raise ValueError(f'slots to take must be an int in 1..{self.count}, got {k!r}')
        if self.held:
            raise RuntimeError(f'this slot set already holds slots {self.held}; release() them first')
        ensure_dir(self.directory)
        taken = []
        try:
            for index in range(self.count):
                if self.count - index < k - len(taken):
                    break  # not enough slots left to reach k
                if try_exclusive(self._fd(index)):
                    taken.append(index)
                    if len(taken) == k:
                        self.held = taken
                        return list(taken)
        except BaseException:
            self._drop(taken)
            raise
        self._drop(taken)
        return None

    def _drop(self, indexes):
        for index in indexes:
            try:
                unlock(self._fds[index])
            except (OSError, LockError):  # closing is the release that cannot fail to drop the lock
                _close(self._fds.pop(index))

    def release(self):
        """Release every held slot and close every slot descriptor."""
        self.held = []
        fds, self._fds = self._fds, {}
        for fd in fds.values():
            _close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


# ---------------------------------------------------------------------------------------------- admission

@dataclass
class _Admission:
    directory: Path
    fd: int

    def read_counter(self):
        os.lseek(self.fd, COUNTER_OFFSET, os.SEEK_SET)
        raw = os.read(self.fd, COUNTER_WIDTH)
        text = raw.decode('ascii', 'replace').strip()
        return int(text) if text.isdigit() else 0

    def write_counter(self, value):
        os.lseek(self.fd, COUNTER_OFFSET, os.SEEK_SET)
        os.write(self.fd, f'{value:0{COUNTER_WIDTH}d}'.encode('ascii'))


@contextlib.contextmanager
def admission(directory, timeout=ADMISSION_TIMEOUT_S, poll_s=ADMISSION_POLL_S):
    """Hold the short exclusive admission lock of `directory` (file admission.lock) for the body.
    Raises AdmissionTimeout after `timeout` seconds; not re-entrant within one process (RuntimeError)."""
    directory = Path(directory)
    key = _key(directory)
    if key in _ADMISSIONS:
        raise RuntimeError(f'the admission lock of {directory} is already held by this process')
    ensure_dir(directory)
    fd = open_lock_file(directory / ADMISSION_FILE)
    try:
        deadline = time.monotonic() + timeout
        while not try_exclusive(fd):
            if time.monotonic() >= deadline:
                raise AdmissionTimeout(f'the admission lock {directory / ADMISSION_FILE} stayed busy for {timeout:g} s. '
                                       f'Fix: retry; if it persists, end the stuck orion-run process (the lock frees '
                                       f'itself when it exits; never delete the file).')
            time.sleep(poll_s)
        _ADMISSIONS[key] = _Admission(directory, fd)
        try:
            yield _ADMISSIONS[key]
        finally:
            _ADMISSIONS.pop(key, None)
            with contextlib.suppress(OSError, LockError):
                unlock(fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


# ---------------------------------------------------------------------------------------------- tickets

@dataclass(frozen=True)
class TicketInfo:
    seq: int
    path: Path
    info: dict = field(default_factory=dict)


def _ticket_entries(directory):
    """(seq, path) of every ticket-shaped name in `directory`, in sequence order."""
    try:
        names = os.listdir(str(directory))
    except OSError:
        return []
    found = []
    for name in names:
        match = TICKET_RE.fullmatch(name)
        if match:
            found.append((int(match.group(1)), Path(directory) / name))
    return sorted(found)


def _is_regular(path):
    try:
        return stat.S_ISREG(os.lstat(str(path)).st_mode)
    except OSError:
        return False


def _read_info(fd):
    try:
        os.lseek(fd, INFO_OFFSET, os.SEEK_SET)
        raw = os.read(fd, INFO_READ_MAX + 1)
        data = json.loads(raw.decode('utf-8')) if 0 < len(raw) <= INFO_READ_MAX else {}
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class Ticket:
    """A waiter's place in the queue: a ticket file this process keeps locked until close()."""

    def __init__(self, seq, path, fd, info):
        self.seq = seq
        self.path = path
        self._fd = fd
        self.info = info

    @classmethod
    def create(cls, directory, info=None, timeout=ADMISSION_TIMEOUT_S):
        """A new ticket with the next sequence number. Uses the admission lock this process holds for `directory`,
        or takes it for the creation only. `info` (a JSON object, <= 4096 bytes) is readable by live_tickets()."""
        info = dict(info or {})
        payload = json.dumps(info, separators=(',', ':')).encode('utf-8')
        if len(payload) > INFO_READ_MAX:
            raise ValueError(f'ticket info is {len(payload)} bytes; the limit is {INFO_READ_MAX}')
        directory = Path(directory)
        held = _ADMISSIONS.get(_key(directory))
        if held is not None:
            return cls._create_locked(held, info, payload)
        with admission(directory, timeout) as adm:
            return cls._create_locked(adm, info, payload)

    @classmethod
    def _create_locked(cls, adm, info, payload):
        # Round-1 finding m3: only regular files count for the next number (a planted folder or link named like a
        # ticket never pushes it); a counter at or above the limit is garbage. If a dead file still pushes the number
        # past the limit, the dead tickets are cleaned and only live ones count; past the limit even then: LockError.
        counter = adm.read_counter()
        counter = counter if counter < SEQ_LIMIT else 0
        regular = [seq for seq, path in _ticket_entries(adm.directory) if _is_regular(path)]
        seq = max(counter, regular[-1] if regular else 0) + 1
        if seq >= SEQ_LIMIT:
            live = live_tickets(adm.directory)
            seq = max(counter, live[-1].seq if live else 0) + 1
        while True:
            if seq >= SEQ_LIMIT:
                raise LockError(f'the ticket sequence in {adm.directory} reached {seq}, above the {SEQ_WIDTH}-digit '
                                f'limit, because a live process holds a ticket with that number. Fix: end the process '
                                f'that holds ticket-{seq - 1}.lock (or the highest ticket file there); the files free '
                                f'themselves when it exits.')
            path = adm.directory / f'ticket-{seq:0{SEQ_WIDTH}d}.lock'
            try:
                fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
                break
            except FileExistsError:
                seq += 1
            except OSError as error:
                raise LockError(f'cannot create the ticket {path} ({error.strerror or error}). Fix: make the folder '
                                f'{adm.directory} writable.') from error
        try:
            if not try_exclusive(fd):
                raise LockError(f'the new ticket {path} is locked by another process. Fix: remove nothing; retry.')
            os.lseek(fd, INFO_OFFSET, os.SEEK_SET)
            os.write(fd, payload)
            adm.write_counter(seq)
        except BaseException:
            _close(fd)
            with contextlib.suppress(OSError):
                os.remove(str(path))
            raise
        _OWN_TICKETS[_key(path)] = info
        return cls(seq, path, fd, info)

    def close(self):
        """Leave the queue: unlock, close and remove the ticket file (removal errors are ignored; a reader cleans)."""
        if self._fd is None:
            return
        _OWN_TICKETS.pop(_key(self.path), None)
        _close(self._fd)
        self._fd = None
        with contextlib.suppress(OSError):
            os.remove(str(self.path))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def sweep_markers(directory):
    """Remove nesting markers (held-<pid>.lock) that nobody holds: a killed slots run leaves its file behind. Call it
    inside admission(directory). A marker younger than MARKER_MIN_AGE_S is left alone (its creator may not have locked
    it yet); a marker that is locked, unopenable or not a regular file is left alone. Returns the names removed."""
    directory = Path(directory)
    if _key(directory) not in _ADMISSIONS:
        raise RuntimeError(f'sweep_markers() must run inside admission({directory!s})')
    try:
        names = os.listdir(str(directory))
    except OSError:
        return []
    removed = []
    now = time.time()
    for name in names:
        if not MARKER_RE.fullmatch(name):
            continue
        path = directory / name
        try:
            info = os.lstat(str(path))
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or now - info.st_mtime < MARKER_MIN_AGE_S:
            continue
        try:
            fd = os.open(str(path), os.O_RDWR | _NOFOLLOW)
        except OSError:
            continue
        stale = False
        try:
            if try_exclusive(fd):
                stale = True
                unlock(fd)
        except (OSError, LockError):
            pass
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)
        if stale:
            with contextlib.suppress(OSError):
                os.remove(str(path))
                removed.append(name)
    return removed


def live_tickets(directory):
    """Live tickets of `directory` in sequence order. Call it inside admission(directory): a ticket is created and
    locked under that lock, so no reader can mistake a fresh ticket for a dead one. A ticket the reader can lock is dead
    and is removed (errors ignored); an entry that cannot be opened is skipped and left alone."""
    directory = Path(directory)
    if _key(directory) not in _ADMISSIONS:
        raise RuntimeError(f'live_tickets() must run inside admission({directory!s})')
    result = []
    for seq, path in _ticket_entries(directory):
        own = _OWN_TICKETS.get(_key(path))
        if own is not None:
            result.append(TicketInfo(seq, path, dict(own)))
            continue
        try:
            fd = open_lock_file(path, create=False)
        except LockError:
            continue  # vanished, a folder, a link, or unreadable: not counted, not removed
        dead = False
        try:
            if try_exclusive(fd):
                dead = True
            else:
                result.append(TicketInfo(seq, path, _read_info(fd)))
        except LockError:
            pass
        finally:
            _close(fd)
        if dead:
            with contextlib.suppress(OSError):
                os.remove(str(path))
    return result
