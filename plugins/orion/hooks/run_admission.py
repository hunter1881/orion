"""Admission of a slots-mode run: FIFO queue, CPU slots and free RAM.

Standard library only; Python 3.9+; Windows and POSIX.

Used only in heavy_run_mode `slots`; `serial` keeps orion_run.heavy_lock unchanged. `acquire_slots(...)` is a context
manager: it waits until the run may start, holds what the run needs for the body, and releases it on any exit.

Each try runs inside ONE admission() section of run_locks (short, machine-wide, exclusive): the live tickets are read,
the decision is made and the locks are taken there, so no two waiters decide on the same free resources.

* Queue. A waiter creates its ticket (run_locks.Ticket, info = its weight) in its first section and keeps it until it is
  admitted. The oldest live ticket is the head.
* Fairness rule (replaces the "backfill" wording of the plan; orchestrator decision 2026-11-30). The head starts as soon
  as it fits. A later ticket starts only if it fits AND, after it starts, the head would still fit with what is left:
  free slots - k >= head.cpu, and (when RAM is read) free RAM - my RAM >= head RAM + margin. An exclusive head
  therefore blocks every later start (nothing would be left for it), and a later exclusive waiter never starts before
  the head. The rule never delays the head; it only lets a later run use what the head cannot use anyway.
* What a run takes. A shared run (not exclusive): the legacy lock shared (run_locks.try_shared) and k slots
  (run_locks.SlotSet, all-or-nothing). An exclusive run: the legacy lock exclusive only (run_locks.try_exclusive, the
  very call of older orion-run versions), which already excludes every shared holder. On any miss everything taken in
  that try is released before the section ends.
* RAM. A shared run starts only if available RAM - RAM declared by runs admitted in the last RECENT_WINDOW_S seconds >=
  weight.ram_gb + settings.ram_margin_gb (the live reading lags behind a run that has just started). The head check uses
  the same number. An EXCLUSIVE run skips the RAM check (orchestrator decision 2026-11-30): it runs alone, so slots must
  not make it wait longer than serial mode would; it still records its declared RAM in the recent admissions. Readers: Windows GlobalMemoryStatusEx.ullAvailPhys (ctypes, dwLength set); Linux /proc/meminfo
  MemAvailable; any other system: no reading, the RAM check is skipped and one note is printed. GB means 2**30 bytes.
* Recent admissions. A small JSON file (RECENT_FILE in the slots folder) lists {pid, ram_gb, at} of recent admissions.
  It is read and written only inside admission(), written by atomic replace. `at` is time.time(), not the monotonic
  clock: monotonic values are not comparable across processes; a wall-clock step only shortens or ends the 30-s window
  (accepted, see the table). Entries older than the window are dropped; whether their process still runs is not checked.
* Messages to `stream`: once when the run starts waiting, then at most every MESSAGE_EVERY_S seconds, naming what it
  waits for. After wait_max_s it raises orion_run.LockTimeout (wait_max_s = 0: exactly one try). A lock file that cannot be
  used raises orion_run.LockError. Both carry a "Fix:" hint.
* Wait causes. `wait_by`, an optional dict of the caller, collects the seconds waited per cause; it is measured only and
  decides nothing. The time from a missed try to the next try goes to the cause of the missed try: `ram` (the live
  reading alone is below what this run needs), `ram_recent` (the live reading is enough, only the recent admissions
  block it), `cpu` (slots), `queue` (behind the head ticket), `lock` (the legacy lock is held), `admission` (the
  admission section was busy; here the time blocked inside the missed try counts too). The time blocked entering the
  section of a try that then gets in also goes to `admission`, from ADMISSION_CHARGE_MIN_S on. A run that gives up or is
  interrupted keeps what it waited for so far; a run admitted at its first try leaves the dict empty unless it was
  blocked entering the section.

Not done here (done by orion_run.py): the holder hint file, ORION_HEAVY_LOCK_HELD and the held marker for nested runs,
telemetry, xdist. NOTE: orion_run.py runs as `__main__`, so it registers itself as sys.modules['orion_run'] before importing
this module; the LockTimeout and LockError raised here are then the classes it catches.

Threat table (skill orion:threat-analysis; scope: agent or user mistakes and planted or garbage files, not a local
attacker; the lock primitives' own rows are in run_locks.py):

| Input | Who controls it | Worst value | Threat | Defense | Test |
|---|---|---|---|---|---|
| Ticket info of another waiter (JSON after the locked byte) | any process that writes a ticket, an older or buggy version | not JSON, {}, cpu "4"/0/-1/True/huge, ram_gb NaN/inf/-1, exclusive "no", label with escape codes | Tampering of fairness (a later run jumps a head), DoS, terminal injection | a ticket whose info does not parse to a valid weight is read as an EXCLUSIVE head (safe side: nothing starts beside it, and it never lets anyone jump it; it ends when that live waiter leaves or dies, because only live tickets count). Ignoring it instead could let small runs starve a real exclusive run. Labels are sanitized (orion_run.sanitize) | test_bad_ticket_info_is_an_exclusive_head, test_demand_from_info_* |
| Recent-admissions file | runs under the admission lock; a mistake or a planted file | not JSON, a folder, huge, entries with bad fields, `at` in the future | DoS (a run never starts) or RAM overcommit (freeze) | read capped at RECENT_READ_MAX bytes; any parse problem gives an empty list and the file is rewritten at the next admission; an entry counts only if ram_gb is finite >= 0 and 0 <= now - at <= window; at most RECENT_MAX entries. Garbage gives a 30-s window of weaker RAM protection at worst (the live reading still applies), never a stuck queue | test_recent_garbage_*, test_recent_admission_is_subtracted |
| Temp file of the atomic write | a planted file or link with that name | a link to another file | Tampering (writing through a link) | the temp name is removed first and created with O_EXCL (a link is never followed); then os.replace | test_recent_write_does_not_follow_planted_temp |
| Wall clock of the `at` field (time.time) | the OS, NTP, the user | a step back of minutes, a step forward | RAM overcommit or a long stall | an entry counts only while 0 <= now - at <= 30 s: a step back drops entries (weaker RAM protection for at most one window, accepted), a step forward ends the window early (same); waits and the deadline use the monotonic clock | test_recent_entries_outside_the_window_or_invalid_are_dropped |
| A miss in the middle of a try | this run | slots busy after the shared legacy lock was taken | DoS (a waiter keeps exclusive runs out) | every miss releases what that try took before the section ends | test_a_waiter_holds_nothing_between_tries |
| RAM reader | the OS; a test | exception, None, NaN, negative | DoS or overcommit | a reader error or a non-finite or negative value is "no reading": the RAM check is skipped with one note (CPU slots still bound the load); fail open is chosen because a closed check would block every run forever on that machine | test_bad_ram_reading_skips_check_with_one_note |
| RAM of an exclusive run | the weight (user config, CLI, inference) | exclusive run with little free RAM | Freeze by overcommit | not guarded on purpose: an exclusive run is alone on the machine (it holds the legacy lock exclusively), exactly as in serial mode; a RAM wait would make slots slower than serial. Shared runs keep the check | test_exclusive_run_skips_the_ram_check |
| Weight and settings from the caller | run_slots (user config, CLI) | cpu above the budget or < 1, ram_gb negative | overlap beyond the budget | a shared weight whose cpu is outside 1..cpu_slots is handled as exclusive (safe side); ram_gb below 0 counts as 0 | test_out_of_budget_weight_runs_exclusive |
| Admission lock busy (a stuck process) | another run | held for minutes | DoS | each try waits at most min(10 s, the time left); a busy section is a miss, the run keeps its place and gives up at wait_max_s with LockTimeout | test_busy_admission_is_a_miss_then_timeout |
| Interrupt or exception inside the wait or the body | user (Ctrl-C), the command | KeyboardInterrupt between taking the lock and the slots | DoS (a reservation left behind) | one try/finally releases slots, legacy lock and ticket on every exit; the kernel releases them if the process dies | test_release_on_exception, test_release_on_keyboard_interrupt |

Untested here: the Linux and other-OS RAM readers run only through their parsing function on this machine (no POSIX
Python); the POSIX lock behaviour is the run_locks contract.
"""
import contextlib
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the launcher runs with -I: sibling modules are not on the path
import orion_run  # noqa: E402
import run_locks  # noqa: E402

TOOL = 'orion-run'
RECENT_FILE = 'recent-admissions.json'
RECENT_WINDOW_S = 30.0
RECENT_READ_MAX = 65536
RECENT_MAX = 256
MESSAGE_EVERY_S = 30.0
LABEL_MAX = 80
GB = float(1 << 30)
MIN_POLL_S = 0.01
ADMISSION_CHARGE_MIN_S = 0.05  # entering the section faster than this is not a wait (wait_by)
MEMINFO = '/proc/meminfo'


# ---------------------------------------------------------------------------------------------- RAM readers

def parse_meminfo(text, field='MemAvailable'):
    """GB of `field` (MemAvailable, MemTotal) in a /proc/meminfo text, or None when the line is missing or malformed."""
    for line in text.splitlines():
        name, _, rest = line.partition(':')
        if name.strip() == field:
            parts = rest.split()
            if parts and parts[0].isdigit() and (len(parts) == 1 or parts[1].lower() == 'kb'):
                return int(parts[0]) * 1024 / GB
            return None
    return None


def _linux_meminfo_gb(field):
    with open(MEMINFO, encoding='ascii', errors='replace') as handle:
        return parse_meminfo(handle.read(65536), field)


def _windows_status():
    import ctypes
    from ctypes import wintypes

    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [('dwLength', wintypes.DWORD), ('dwMemoryLoad', wintypes.DWORD),
                    ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                    ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                    ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                    ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]

    status = MemoryStatusEx()
    status.dwLength = ctypes.sizeof(MemoryStatusEx)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MemoryStatusEx)]
    kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return status


def read_available_ram_gb():
    """Available physical RAM of this machine in GB, or None when this system gives no reading."""
    if os.name == 'nt':
        status = _windows_status()
        return None if status is None else status.ullAvailPhys / GB
    if sys.platform.startswith('linux'):
        return _linux_meminfo_gb('MemAvailable')
    return None


def read_total_ram_gb():
    """Total physical RAM of this machine in GB, or None when unknown (any error included): no clamp then."""
    try:
        if os.name == 'nt':
            status = _windows_status()
            return None if status is None else status.ullTotalPhys / GB
        if sys.platform.startswith('linux'):
            return _linux_meminfo_gb('MemTotal')
    except Exception:  # noqa: BLE001 - unknown total: no clamp
        return None
    return None


# ---------------------------------------------------------------------------------------------- demands

@dataclass(frozen=True)
class Demand:
    """What one run (mine, or a ticket's) needs: k slots and RAM, or the machine alone."""
    cpu: int
    ram_gb: float
    exclusive: bool
    label: str


def _valid_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_ram(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def demand_from_info(info, count):
    """The demand of another waiter's ticket. Anything that is not a valid shared weight within the budget `count` is
    read as exclusive: the safe side, it never lets a later run start beside it."""
    info = info if isinstance(info, dict) else {}
    label = orion_run.sanitize(info.get('label'), LABEL_MAX) or 'a run with an unreadable ticket'
    cpu, ram, exclusive = info.get('cpu'), info.get('ram_gb'), info.get('exclusive')
    if (exclusive is False and _valid_int(cpu) and 1 <= cpu <= count and _valid_ram(ram)):
        return Demand(cpu, float(ram), False, label)
    return Demand(count, float(ram) if _valid_ram(ram) else 0.0, True, label)


def my_demand(weight, count, label):
    """My own demand; a shared weight outside 1..count runs exclusive (safe side)."""
    ram = float(weight.ram_gb) if _valid_ram(weight.ram_gb) else 0.0
    cpu = weight.cpu
    if weight.exclusive or not _valid_int(cpu) or not 1 <= cpu <= count:
        return Demand(count, ram, True, label)
    return Demand(cpu, ram, False, label)


def ticket_info(demand):
    return {'cpu': demand.cpu, 'ram_gb': demand.ram_gb, 'exclusive': demand.exclusive, 'label': demand.label,
            'pid': os.getpid()}


# ---------------------------------------------------------------------------------------------- the rule

def ram_reason(free_gb, recent_gb, need_gb, ram_gb, margin_gb):
    return (f'RAM: {free_gb:.1f} GB free (after {recent_gb:.1f} GB declared by runs started in the last '
            f'{RECENT_WINDOW_S:g} s), {need_gb:.1f} GB needed ({ram_gb:g} GB declared + {margin_gb:g} GB margin)')


def head_blocks(me, head, free_slots, ram_free, margin_gb):
    """True when starting `me` now would leave too little for the waiting `head` (the fairness rule). `free_slots` is
    counted before I take mine; `ram_free` is None when RAM is not read."""
    if head.exclusive or me.exclusive:
        return True
    if free_slots - me.cpu < head.cpu:
        return True
    return ram_free is not None and ram_free - me.ram_gb < head.ram_gb + margin_gb


def head_reason(head):
    kind = 'needs the machine alone' if head.exclusive else f'needs {head.cpu} slots and {head.ram_gb:g} GB'
    return f"behind '{head.label}' (head of the queue, {kind})"


# ---------------------------------------------------------------------------------------------- recent admissions

def _now_wall():
    return time.time()


def load_recent(directory, now):
    """Valid entries of the recent-admissions file inside the window, newest last. Garbage gives []."""
    try:
        with open(os.path.join(str(directory), RECENT_FILE), 'rb') as handle:
            raw = handle.read(RECENT_READ_MAX + 1)
        data = json.loads(raw.decode('utf-8')) if len(raw) <= RECENT_READ_MAX else None
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    kept = []
    for entry in data[-RECENT_MAX:]:
        if not isinstance(entry, dict):
            continue
        ram, at = entry.get('ram_gb'), entry.get('at')
        if not _valid_ram(ram) or not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
            continue
        if 0 <= now - at <= RECENT_WINDOW_S:
            pid = entry.get('pid')
            kept.append({'pid': pid if _valid_int(pid) else 0, 'ram_gb': float(ram), 'at': float(at)})
    return kept


def write_recent(directory, entries):
    """Atomic replace of the recent-admissions file; call inside admission(). Raises OSError on failure."""
    directory = str(directory)
    target = os.path.join(directory, RECENT_FILE)
    temp = os.path.join(directory, f'.{RECENT_FILE}.{os.getpid()}.tmp')
    with contextlib.suppress(FileNotFoundError):
        os.remove(temp)  # a planted file or link with this name is removed, never written through
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(entries[-RECENT_MAX:], handle, separators=(',', ':'))
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(temp)
        raise


# ---------------------------------------------------------------------------------------------- acquisition

class _Wait(Exception):
    """One try missed; the text says what the run waits for, `cause` is its key in wait_by (module docstring)."""

    def __init__(self, cause, text):
        super().__init__(text)
        self.cause = cause


def _charge(wait_by, pending, now):
    """Add the time since `pending` (cause, start), if any, to wait_by. Measured only: it never raises into the run."""
    if wait_by is None or pending is None:
        return
    with contextlib.suppress(Exception):
        cause, start = pending
        wait_by[cause] = wait_by.get(cause, 0.0) + max(0.0, now - start)


class _Run:
    """The state of one acquisition: one legacy descriptor, one SlotSet, one ticket, probe descriptors."""

    def __init__(self, directory, demand, settings, stream, ram_reader, count):
        self.directory = directory
        self.demand = demand
        self.margin = float(settings.ram_margin_gb)
        self.stream = stream
        self.ram_reader = ram_reader
        self.count = count
        self.lock = run_locks.lock_path()
        self.legacy_fd = None
        self.legacy_shared = None  # None: not held; True or False: held in that mode
        self.slots = run_locks.SlotSet(directory, count)
        self.ticket = None
        self.probes = {}  # slot index -> descriptor used only to count free slots (lock, then unlock at once)
        self.ram_noted = False

    # -- readings

    def read_ram(self):
        try:
            value = self.ram_reader()
        except Exception as error:  # noqa: BLE001 - any reader failure is "no reading"
            value, why = None, f'the reader failed ({error})'
        else:
            why = 'this system gives no reading'
        if value is not None and (not isinstance(value, (int, float)) or isinstance(value, bool)
                                  or not math.isfinite(value) or value < 0):
            value, why = None, f'the reading {value!r} is not a valid number of GB'
        if value is None and not self.ram_noted:
            self.ram_noted = True
            print(f'{TOOL}: cannot read the free RAM ({why}); the RAM check is skipped and only CPU slots are '
                  f'counted.', file=self.stream, flush=True)
        return None if value is None else float(value)

    def free_slots(self):
        free = 0
        for index in range(self.count):
            fd = self.probes.get(index)
            if fd is None:
                fd = self.probes[index] = run_locks.open_lock_file(self.slots.path(index))
            if run_locks.try_exclusive(fd):
                free += 1
                run_locks.unlock(fd)
        return free

    def legacy_reason(self):
        holder = orion_run.read_holder(self.lock)
        hint = orion_run.describe_holder(holder) if holder.get('pid') else ''
        if self.demand.exclusive:
            return ('the heavy-run lock is still in use (slot runs, or an exclusive or older-version run'
                    + (f': {hint}' if hint else '') + '); an exclusive run needs the machine alone')
        return 'the heavy-run lock is held exclusively by ' + (hint or 'another heavy run (holder details unavailable)')

    # -- legacy lock

    def take_legacy(self, shared):
        if self.legacy_fd is None:
            self.legacy_fd = run_locks.open_lock_file(self.lock)
        ok = run_locks.try_shared(self.legacy_fd) if shared else run_locks.try_exclusive(self.legacy_fd)
        if ok:
            self.legacy_shared = shared
        return ok

    def drop_legacy(self):
        if self.legacy_shared is not None:
            shared, self.legacy_shared = self.legacy_shared, None
            run_locks.unlock(self.legacy_fd, shared)

    # -- one try, inside admission()

    def try_once(self, now_wall):
        if self.ticket is None:
            self.ticket = run_locks.Ticket.create(self.directory, ticket_info(self.demand))
        tickets = run_locks.live_tickets(self.directory)
        run_locks.sweep_markers(self.directory)  # markers of killed slots runs (they prove nothing once unlocked)
        others = [t for t in tickets if t.seq != self.ticket.seq]
        listed = len(others) < len(tickets)
        # My ticket file gone (removed by hand): every other ticket counts as ahead of me, the safe side.
        ahead = [t for t in others if t.seq < self.ticket.seq] if listed else others
        head_demand = demand_from_info(ahead[0].info, self.count) if ahead else None
        me = self.demand
        if head_demand is not None and (me.exclusive or head_demand.exclusive):
            raise _Wait('queue', head_reason(head_demand))
        recent = load_recent(self.directory, now_wall)
        available = None if me.exclusive else self.read_ram()  # an exclusive run is alone: no RAM wait (decision 2026-11-30)
        recent_gb = sum(e['ram_gb'] for e in recent)
        ram_free = None if available is None else available - recent_gb
        need = me.ram_gb + self.margin
        if ram_free is not None and ram_free < need:
            raise _Wait('ram' if available < need else 'ram_recent',
                        ram_reason(ram_free, recent_gb, need, me.ram_gb, self.margin))
        if not self.take_legacy(shared=not me.exclusive):
            raise _Wait('lock', self.legacy_reason())
        try:
            if not me.exclusive:
                free = self.free_slots()
                if free < me.cpu:
                    raise _Wait('cpu', f'CPU slots: {free} of {self.count} free, {me.cpu} needed')
                if head_demand is not None and head_blocks(me, head_demand, free, ram_free, self.margin):
                    raise _Wait('queue', head_reason(head_demand))
                if self.slots.try_take(me.cpu) is None:
                    raise _Wait('cpu', f'CPU slots: fewer than {me.cpu} of {self.count} free')
            recent.append({'pid': os.getpid(), 'ram_gb': me.ram_gb, 'at': now_wall})
            try:
                write_recent(self.directory, recent)
            except OSError as error:
                print(f'{TOOL}: note: could not record this admission in {self.directory / RECENT_FILE} ({error}); '
                      f'runs starting in the next {RECENT_WINDOW_S:g} s may not count its RAM.',
                      file=self.stream, flush=True)
        except BaseException:
            if self.slots.held:
                self.slots.release()
            self.drop_legacy()
            raise
        self.ticket.close()
        self.ticket = None

    def release(self):
        """Release everything; safe to call more than once."""
        with contextlib.suppress(Exception):
            self.slots.release()
        if self.legacy_fd is not None:
            with contextlib.suppress(Exception):
                self.drop_legacy()
            with contextlib.suppress(OSError):
                os.close(self.legacy_fd)
            self.legacy_fd = None
            self.legacy_shared = None
        if self.ticket is not None:
            with contextlib.suppress(Exception):
                self.ticket.close()
            self.ticket = None
        probes, self.probes = self.probes, {}
        for fd in probes.values():
            with contextlib.suppress(OSError):
                os.close(fd)


@contextlib.contextmanager
def acquire_slots(weight, settings, label, wait_max_s, poll_s, stream, ram_reader=None, clock=time.monotonic,
                  wait_by=None):
    """Wait for this run's turn and resources, hold them for the body, release them on any exit.

    weight: run_slots.Weight (cpu, ram_gb, exclusive); settings: run_slots.Settings (cpu_slots, ram_margin_gb);
    wait_max_s: seconds before orion_run.LockTimeout (0 = one try); poll_s: seconds between tries; stream: where the
    waiting messages go; ram_reader: callable giving free GB or None (default: this machine's reader); clock: monotonic
    seconds for the deadline and the message pace; wait_by: a dict that receives the seconds waited per cause (module
    docstring), or None."""
    count = settings.cpu_slots
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError(f'settings.cpu_slots must be an int >= 1, got {count!r}')
    stream = stream if stream is not None else sys.stderr
    label = orion_run.sanitize(label, LABEL_MAX)
    demand = my_demand(weight, count, label)
    wait_max_s = max(0.0, float(wait_max_s))
    poll_s = max(MIN_POLL_S, float(poll_s))
    reader = ram_reader if ram_reader is not None else read_available_ram_gb
    why = orion_run.sanitize(getattr(weight, 'reason', ''), LABEL_MAX)
    needs = ('this run needs the machine alone' if demand.exclusive else
             f'this run needs {demand.cpu} slots and {demand.ram_gb:g} GB') + (f': {why}' if why else '')
    try:
        directory = run_locks.slots_dir()
        run_locks.ensure_dir(directory)
        run = _Run(directory, demand, settings, stream, reader, count)
    except run_locks.LockError as error:
        raise orion_run.LockError(str(error)) from error
    deadline = clock() + wait_max_s
    told_at = None
    pending = None  # (cause, since): the wait not yet added to wait_by
    try:
        while True:
            try:
                try_at = clock()
                _charge(wait_by, pending, try_at)
                pending = ('admission', try_at)  # until the section is entered
                remaining = max(0.0, deadline - try_at)
                with run_locks.admission(directory, timeout=min(run_locks.ADMISSION_TIMEOUT_S, max(remaining, poll_s))):
                    with contextlib.suppress(Exception):  # measured only: blocked on entry, then this try got in
                        entered = clock()
                        if entered - try_at >= ADMISSION_CHARGE_MIN_S:
                            _charge(wait_by, pending, entered)
                    pending = None
                    run.try_once(_now_wall())
                break
            except _Wait as wait:
                reason = str(wait)
                pending = (wait.cause, clock())
            except run_locks.AdmissionTimeout:
                reason = (f'the admission lock {directory / run_locks.ADMISSION_FILE} is busy (another orion-run is '
                          f'deciding)')
            except run_locks.LockError as error:
                pending = None  # an unusable lock file is not a wait
                raise orion_run.LockError(str(error)) from error
            now = clock()
            if told_at is None or now - told_at >= MESSAGE_EVERY_S:
                told_at = now
                print(f'{TOOL}: waiting for resources ({needs}): {reason}. Waiting up to {wait_max_s / 60:g} min; '
                      f'nothing to remove, it starts when they free.', file=stream, flush=True)
            if now >= deadline:
                raise orion_run.LockTimeout(
                    f'{TOOL}: gave up after {wait_max_s / 60:g} min waiting for resources: {reason}. Fix: wait for '
                    f'those runs to finish, retry with a larger --wait-max, lower --cpu or --ram if this run declares '
                    f'more than it uses, or end a process yourself if it is yours and stuck (every lock frees itself '
                    f'when its process exits; never delete the lock files).')
            time.sleep(max(0.0, min(poll_s, deadline - clock())))
        yield
    finally:
        run.release()
        if pending is not None:  # gave up or interrupted while waiting
            _charge(wait_by, pending, clock())
