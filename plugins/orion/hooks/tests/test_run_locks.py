"""run_locks: legacy lock in shared and exclusive mode, slot sets, tickets and admission. Real subprocess holders.

The four lock facts (Windows, measured 2026-11-30 by the orchestrator) are proven here with real processes, one of them
taking the lock through orion_run's own code to stand for an older plugin version. POSIX branches run only under mocks
on this machine; the flock behaviour itself is not measured here (no POSIX Python).
"""
import contextlib
import errno
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from unittest import mock

import pytest

PLUGIN = Path(__file__).resolve().parents[2]
HOOKS = PLUGIN / 'hooks'
sys.path.insert(0, str(HOOKS))
import orion_run  # noqa: E402
import run_locks  # noqa: E402
from run_locks import SlotSet, Ticket, admission, live_tickets  # noqa: E402

# A venv's python.exe on Windows is a launcher that starts the real interpreter as a child: killing it would leave the
# real holder alive, so holders run on the base interpreter.
PYTHON = getattr(sys, '_base_executable', sys.executable)
RUN = str(HOOKS / 'orion_run.py')
IS_WINDOWS = os.name == 'nt'
windows_only = pytest.mark.skipif(not IS_WINDOWS, reason='Windows lock behaviour')
ONE_POLL_S = orion_run.POLL_S  # "within one poll" of a waiting run

# Holder: takes something according to argv[1], prints one line when it holds it, then sleeps until killed.
HOLDER = r'''
import json, os, subprocess, sys, time
sys.path.insert(0, sys.argv[2])
import run_locks
mode, args = sys.argv[1], sys.argv[3:]
keep = []
if mode == 'old':
    import orion_run
    ctx = orion_run.heavy_lock('old-version', 'old command', wait_max_s=0)
    ctx.__enter__()
    keep.append(ctx)
    print('held', flush=True)
elif mode in ('shared', 'exclusive'):
    fd = run_locks.open_lock_file(run_locks.lock_path())
    ok = run_locks.try_shared(fd) if mode == 'shared' else run_locks.try_exclusive(fd)
    print('held' if ok else 'busy', flush=True)
elif mode == 'slots':
    s = run_locks.SlotSet(args[0], int(args[1]))
    keep.append(s)
    print(json.dumps(s.try_take(int(args[2]))), flush=True)
elif mode == 'ticket':
    t = run_locks.Ticket.create(args[0], info={'pid': os.getpid()})
    keep.append(t)
    print(t.seq, flush=True)
elif mode == 'admission':
    ctx = run_locks.admission(args[0])
    ctx.__enter__()
    keep.append(ctx)
    print('held', flush=True)
elif mode == 'spawn':
    s = run_locks.SlotSet(args[0], 1)
    keep.append(s)
    assert s.try_take(1) == [0]
    g = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'], close_fds=False)
    print(g.pid, flush=True)
elif mode == 'race':
    directory, count, k, attempts, go, out = args[0], int(args[1]), int(args[2]), int(args[3]), args[4], args[5]
    while not os.path.exists(go):
        time.sleep(0.001)
    holds, misses = [], 0
    for _ in range(attempts):
        s = run_locks.SlotSet(directory, count)
        got = s.try_take(k)
        if got is None:
            misses += 1
            time.sleep(0.0005)
            continue
        begin = time.perf_counter_ns()
        time.sleep(0.002)
        end = time.perf_counter_ns()
        holds.append([begin, end, got])
        s.release()
    with open(out, 'w') as handle:
        json.dump({'holds': holds, 'misses': misses}, handle)
    sys.exit(0)
time.sleep(120)
'''


@pytest.fixture
def holders():
    """Start holders; every one still running is killed at teardown."""
    procs = []

    def start(mode, *args):
        proc = subprocess.Popen([PYTHON, '-I', '-c', HOLDER, mode, str(HOOKS), *map(str, args)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        procs.append(proc)
        line = proc.stdout.readline().strip()
        if not line:
            proc.kill()
            raise AssertionError(f'holder {mode} printed nothing: {proc.communicate(timeout=10)[1]}')
        return proc, line

    yield start
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        proc.stdout.close()
        proc.stderr.close()


@pytest.fixture
def slots():
    return run_locks.slots_dir()


def legacy_fd():
    return run_locks.open_lock_file(run_locks.lock_path())


def kill_and_time(proc, probe):
    """Kill `proc` (TerminateProcess / SIGKILL) and return the seconds until `probe()` is true (fails past one poll)."""
    began = time.monotonic()
    proc.kill()
    while not probe():
        elapsed = time.monotonic() - began
        assert elapsed < ONE_POLL_S, f'not released within one poll ({ONE_POLL_S} s)'
        time.sleep(0.005)
    return time.monotonic() - began


def pid_alive(pid):
    if IS_WINDOWS:
        import ctypes
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x00100000, 0, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def kill_pid(pid):
    if IS_WINDOWS:
        subprocess.run(['taskkill', '/F', '/PID', str(pid)], capture_output=True)
    else:
        with contextlib.suppress(OSError):
            os.kill(pid, 9)


# ------------------------------------------------------------------------------------------------ paths

def test_lock_path_matches_orion_run(monkeypatch, tmp_path):
    assert run_locks.lock_path() == orion_run.lock_path()  # ORION_HEAVY_LOCK set by conftest
    monkeypatch.delenv(run_locks.LOCK_ENV)
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    assert run_locks.lock_path() == orion_run.lock_path()
    posix_paths = [mock.patch.object(module, 'Path', PurePosixPath) for module in (run_locks, orion_run)]
    with mock.patch.object(os, 'name', 'posix'), posix_paths[0], posix_paths[1]:
        assert run_locks.default_lock_path() == orion_run.default_lock_path() == \
            PurePosixPath(str(tmp_path / 'state'), 'orion', 'heavy-run.lock')


def test_slots_dir_is_next_to_the_legacy_lock(isolated_heavy_lock):
    assert run_locks.slots_dir() == isolated_heavy_lock.parent / 'slots'


def test_slots_dir_is_created_0o700(slots):
    with mock.patch.object(run_locks.os, 'makedirs') as makedirs:
        run_locks.ensure_dir(slots)
    makedirs.assert_called_once_with(str(slots), mode=0o700, exist_ok=True)


def test_unwritable_slots_dir_is_a_lock_error_with_a_fix(tmp_path):
    blocker = tmp_path / 'file'
    blocker.write_text('x')
    with pytest.raises(run_locks.LockError, match='Fix:'):
        run_locks.ensure_dir(blocker / 'slots')


# ------------------------------------------------------------------------------------------------ the four lock facts

@windows_only
def test_fact1_old_version_holder_denies_shared(holders):
    holder, line = holders('old')
    assert line == 'held'
    fd = legacy_fd()
    try:
        assert run_locks.try_shared(fd) is False
        assert run_locks.try_exclusive(fd) is False
    finally:
        os.close(fd)


def test_fact2_two_shared_holders_coexist(holders):
    _, first = holders('shared')
    _, second = holders('shared')
    assert (first, second) == ('held', 'held')
    fd = legacy_fd()
    try:
        assert run_locks.try_shared(fd) is True
    finally:
        run_locks.unlock(fd, shared=True)
        os.close(fd)


def test_fact3_shared_holder_denies_old_version_and_exclusive(holders):
    holders('shared')
    fd = legacy_fd()
    try:
        assert orion_run._try_lock(fd) is False  # the exact call of the current (older) orion_run
        assert run_locks.try_exclusive(fd) is False
    finally:
        os.close(fd)
    # the real old CLI path: an orion-run started now gives up at once with exit 75
    result = subprocess.run([PYTHON, '-I', RUN, '--wait-max', '0', '--', PYTHON, '-c', 'pass'], capture_output=True,
                            text=True, timeout=30)
    assert result.returncode == orion_run.EXIT_BUSY, result.stderr


def test_fact4_killed_shared_holder_releases_at_once(holders):
    holder, _ = holders('shared')
    fd = legacy_fd()
    try:
        assert run_locks.try_exclusive(fd) is False
        elapsed = kill_and_time(holder, lambda: run_locks.try_exclusive(fd))
    finally:
        os.close(fd)
    assert elapsed < ONE_POLL_S


def test_exclusive_holder_denies_shared_and_old_version(holders):
    _, line = holders('exclusive')
    assert line == 'held'
    fd = legacy_fd()
    try:
        assert run_locks.try_shared(fd) is False
        assert orion_run._try_lock(fd) is False
    finally:
        os.close(fd)


def test_old_version_holder_cannot_start_under_a_shared_new_one_and_shared_waits_for_old(holders):
    old, _ = holders('old')
    _, line = holders('shared')
    assert line == 'busy'
    fd = legacy_fd()
    try:
        elapsed = kill_and_time(old, lambda: run_locks.try_shared(fd))
    finally:
        os.close(fd)
    assert elapsed < ONE_POLL_S


def test_unlock_lets_another_process_take_it(holders):
    fd = legacy_fd()
    try:
        assert run_locks.try_shared(fd)
        run_locks.unlock(fd, shared=True)
        _, line = holders('exclusive')
        assert line == 'held'
    finally:
        os.close(fd)
    fd = legacy_fd()
    try:
        assert run_locks.try_exclusive(fd) is False
    finally:
        os.close(fd)


def test_exclusive_unlock_lets_another_process_take_it(holders):
    fd = legacy_fd()
    try:
        assert run_locks.try_exclusive(fd)
        run_locks.unlock(fd)
        _, line = holders('shared')
        assert line == 'held'
    finally:
        os.close(fd)


# ------------------------------------------------------------------------------------------------ slots

def test_slotset_takes_in_ascending_order_and_releases(slots):
    with SlotSet(slots, 4) as first, SlotSet(slots, 4) as second:
        assert first.try_take(2) == [0, 1]
        assert second.try_take(2) == [2, 3]
        assert SlotSet(slots, 4).try_take(1) is None
        first.release()
        assert second.held == [2, 3]
    assert sorted(p.name for p in slots.iterdir()) == ['slot-00', 'slot-01', 'slot-02', 'slot-03']


def test_slot_names_are_zero_padded_to_two_or_more_digits(slots):
    with SlotSet(slots, 101) as s:
        assert s.path(3).name == 'slot-03' and s.path(100).name == 'slot-100'


def test_miss_releases_every_slot_it_took(slots, holders):
    with SlotSet(slots, 3) as low, SlotSet(slots, 3) as last:
        assert low.try_take(2) == [0, 1]
        assert last.try_take(1) == [2]
        low.release()
        with SlotSet(slots, 3) as s:
            assert s.try_take(3) is None  # takes 0 and 1, misses 2
            assert s.held == []
            with SlotSet(slots, 3) as other:
                assert other.try_take(2) == [0, 1]  # the miss above gave 0 and 1 back
            last.release()
            _, line = holders('slots', slots, 3, 3)  # and so does another process see them
            assert json.loads(line) == [0, 1, 2]


def test_slots_at_or_above_count_are_ignored(slots):
    """After a budget cut, slots 4 and 5 still held by a run of the old budget do not count for a set of 4."""
    with SlotSet(slots, 6) as low, SlotSet(slots, 6) as high:
        assert low.try_take(4) == [0, 1, 2, 3]
        assert high.try_take(2) == [4, 5]
        low.release()
        with mock.patch.object(run_locks, 'open_lock_file', wraps=run_locks.open_lock_file) as opened:
            with SlotSet(slots, 4) as cut:
                assert cut.try_take(4) == [0, 1, 2, 3]
        assert sorted(call.args[0].name for call in opened.call_args_list) == ['slot-00', 'slot-01', 'slot-02',
                                                                               'slot-03']


def test_slotset_rejects_bad_counts(slots):
    for bad in (0, -1, True, 2.0, '3', None):
        with pytest.raises(ValueError):
            SlotSet(slots, bad)
    with SlotSet(slots, 3) as s:
        for bad in (0, 4, -1, True, 1.0):
            with pytest.raises(ValueError):
                s.try_take(bad)
        assert s.try_take(1) == [0]
        with pytest.raises(RuntimeError):
            s.try_take(1)


def test_slot_file_content_untouched(slots):
    slots.mkdir(parents=True)
    planted = slots / 'slot-00'
    planted.write_bytes(b'precious bytes')
    before = hashlib.sha256(planted.read_bytes()).hexdigest()
    with SlotSet(slots, 2) as s:
        assert s.try_take(2) == [0, 1]
    assert hashlib.sha256(planted.read_bytes()).hexdigest() == before


def test_slot_descriptors_are_opened_once_per_run(slots):
    with mock.patch.object(run_locks, 'open_lock_file', wraps=run_locks.open_lock_file) as opened:
        with SlotSet(slots, 3) as s, SlotSet(slots, 3) as other:
            assert other.try_take(3) == [0, 1, 2]
            for _ in range(5):
                assert s.try_take(1) is None
            assert sum(1 for call in opened.call_args_list if call.args[0].parent == slots) == 6


def test_race_all_or_nothing_never_overlaps(slots, holders, tmp_path):
    """Two processes race 200 times each for 2 of 3 slots: two holders at once would have to share a slot."""
    go = tmp_path / 'go'
    outs = [tmp_path / 'a.json', tmp_path / 'b.json']
    procs = [subprocess.Popen([PYTHON, '-I', '-c', HOLDER, 'race', str(HOOKS), str(slots), '3', '2', '200', str(go),
                               str(out)], stderr=subprocess.PIPE, text=True) for out in outs]
    try:
        time.sleep(0.3)
        go.write_text('go')
        for proc in procs:
            assert proc.wait(timeout=60) == 0, proc.stderr.read()
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.stderr.close()
    results = [json.loads(out.read_text()) for out in outs]
    for result in results:
        assert result['holds'], 'one racer never got its slots: the race did not happen'
        for _, _, got in result['holds']:
            assert len(got) == 2 and len(set(got)) == 2 and all(0 <= i < 3 for i in got)
    assert sum(r['misses'] for r in results) > 0, 'no contention: the race did not happen'
    assert len(results[0]['holds']) + len(results[1]['holds']) >= 50
    for a_begin, a_end, a_got in results[0]['holds']:
        for b_begin, b_end, b_got in results[1]['holds']:
            if a_begin < b_end and b_begin < a_end:
                pytest.fail(f'overlap: {a_got} and {b_got} held at the same time')
    with SlotSet(slots, 3) as s:
        assert s.try_take(3) == [0, 1, 2]  # nothing leaked


def test_killed_slot_holder_frees_its_slots_within_one_poll(slots, holders):
    proc, line = holders('slots', slots, 3, 3)
    assert json.loads(line) == [0, 1, 2]
    s = SlotSet(slots, 3)
    try:
        elapsed = kill_and_time(proc, lambda: s.try_take(3) == [0, 1, 2])
    finally:
        s.release()
    assert elapsed < ONE_POLL_S


def test_child_cannot_keep_a_slot_after_the_parent_dies(slots, holders):
    proc, line = holders('spawn', slots)
    grandchild = int(line)
    try:
        s = SlotSet(slots, 1)
        try:
            assert s.try_take(1) is None
            kill_and_time(proc, lambda: s.try_take(1) == [0])
            assert pid_alive(grandchild), 'the child must outlive its parent for this test to mean anything'
        finally:
            s.release()
    finally:
        kill_pid(grandchild)


def test_fds_are_not_inheritable(slots):
    fd = legacy_fd()
    try:
        assert os.get_inheritable(fd) is False
    finally:
        os.close(fd)
    with SlotSet(slots, 2) as s:
        s.try_take(2)
        assert all(os.get_inheritable(f) is False for f in s._fds.values()) and len(s._fds) == 2
    with admission(slots) as adm:
        assert os.get_inheritable(adm.fd) is False
        with Ticket.create(slots) as ticket:
            assert os.get_inheritable(ticket._fd) is False


# ------------------------------------------------------------------------------------------------ admission

def test_admission_times_out_while_another_process_holds_it(slots, holders):
    proc, _ = holders('admission', slots)
    began = time.monotonic()
    with pytest.raises(run_locks.AdmissionTimeout, match='Fix:'):
        with admission(slots, timeout=0.2):
            pass
    assert time.monotonic() - began >= 0.2
    kill_and_time(proc, lambda: True)
    proc.wait(timeout=10)
    with admission(slots, timeout=ONE_POLL_S):
        pass


def test_admission_is_not_reentrant_and_live_tickets_needs_it(slots):
    with pytest.raises(RuntimeError, match='inside admission'):
        live_tickets(slots)
    with admission(slots):
        with pytest.raises(RuntimeError, match='already held'):
            with admission(slots):
                pass
    with admission(slots):
        assert live_tickets(slots) == []


# ------------------------------------------------------------------------------------------------ tickets

def test_live_tickets_in_sequence_order_with_other_processes(slots, holders):
    first = Ticket.create(slots)
    other, line = holders('ticket', slots)
    third = Ticket.create(slots)
    try:
        assert int(line) == first.seq + 1 and third.seq == first.seq + 2
        with admission(slots):
            live = live_tickets(slots)
        assert [t.seq for t in live] == [first.seq, first.seq + 1, third.seq]
        assert live[1].info == {'pid': other.pid}
        kill_and_time(other, lambda: True)
        other.wait(timeout=10)
        with admission(slots):
            assert [t.seq for t in live_tickets(slots)] == [first.seq, third.seq]
        assert not (slots / f'ticket-{first.seq + 1:012d}.lock').exists(), 'dead ticket not removed'
    finally:
        first.close()
        third.close()
    assert list(slots.glob('ticket-*')) == []


def test_order_is_by_sequence_never_by_clock(slots):
    tickets = [Ticket.create(slots) for _ in range(3)]
    try:
        now = time.time()
        for age, ticket in zip((0, 1000, 2000), tickets):  # the newest ticket gets the oldest timestamp
            os.utime(ticket.path, (now - age, now - age))
        with admission(slots):
            assert [t.seq for t in live_tickets(slots)] == [t.seq for t in tickets]
    finally:
        for ticket in tickets:
            ticket.close()


def test_sequence_is_monotonic_after_tickets_leave(slots):
    first = Ticket.create(slots)
    first.close()
    second = Ticket.create(slots)
    try:
        assert second.seq == first.seq + 1
    finally:
        second.close()


def test_killed_ticket_holder_stops_counting_within_one_poll(slots, holders):
    proc, line = holders('ticket', slots)
    path = slots / f'ticket-{int(line):012d}.lock'

    def gone():
        with admission(slots):
            return live_tickets(slots) == [] and not path.exists()

    assert not gone()
    elapsed = kill_and_time(proc, gone)
    assert elapsed < ONE_POLL_S


def test_planted_dead_and_odd_ticket_entries(slots):
    slots.mkdir(parents=True)
    (slots / 'ticket-000000000050.lock').write_text('{"pid": 1}')  # never locked: dead
    (slots / 'ticket-000000000007.lock').mkdir()  # a folder named like a ticket
    (slots / 'ticket-12.lock').write_text('')  # wrong width: not a ticket name
    (slots / 'notes.txt').write_text('keep me')
    with Ticket.create(slots) as ticket:
        assert ticket.seq == 51  # never below a ticket name on disk, even a dead one
        with admission(slots):
            assert [t.seq for t in live_tickets(slots)] == [51]
    assert not (slots / 'ticket-000000000050.lock').exists()
    assert (slots / 'ticket-000000000007.lock').is_dir()
    assert (slots / 'ticket-12.lock').exists() and (slots / 'notes.txt').read_text() == 'keep me'


def test_ticket_sequence_survives_garbage_counter(slots):
    with Ticket.create(slots) as first:
        pass
    with open(slots / run_locks.ADMISSION_FILE, 'r+b') as handle:
        handle.seek(run_locks.COUNTER_OFFSET)
        handle.write(b'garbage!garbage!garb')
    keep = Ticket.create(slots)
    try:
        assert keep.seq == 1  # garbage counts as 0 and no ticket is on disk
        with Ticket.create(slots) as later:
            assert later.seq == 2 and later.seq > keep.seq
    finally:
        keep.close()
    assert first.seq == 1


def test_ticket_info_garbage_is_empty(slots, holders):
    big = {'x': 'y' * (run_locks.INFO_READ_MAX + 10)}
    with pytest.raises(ValueError):
        Ticket.create(slots, info=big)
    proc, line = holders('ticket', slots)
    path = slots / f'ticket-{int(line):012d}.lock'
    with open(path, 'r+b') as handle:  # bytes after the locked byte are writable by anyone with access
        handle.seek(run_locks.INFO_OFFSET)
        handle.write(b'[1, 2, 3]  ')
    with admission(slots):
        assert [t.info for t in live_tickets(slots)] == [{}]
    for raw in (b'not json', b'', b'\xff\xfe', b'{' * (run_locks.INFO_READ_MAX + 1)):
        fd = run_locks.open_lock_file(slots / 'probe')
        try:
            os.ftruncate(fd, 0)
            os.write(fd, b'\0' + raw)
            assert run_locks._read_info(fd) == {}
        finally:
            os.close(fd)


def test_ticket_created_inside_an_admission_uses_it(slots):
    with admission(slots):
        with Ticket.create(slots, info={'cpu': 4}) as ticket:
            assert [(t.seq, t.info) for t in live_tickets(slots)] == [(ticket.seq, {'cpu': 4})]


# ------------------------------------------------------------------------------------------------ error handling

class FakeFcntl:
    LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def flock(self, fd, operation):
        self.calls.append((fd, operation))
        if self.error is not None:
            raise self.error


def posix(fake):
    return mock.patch.multiple(run_locks, _WINDOWS=False, fcntl=fake, create=True)


def test_posix_shared_and_exclusive_use_flock_non_blocking():
    fake = FakeFcntl()
    with posix(fake):
        assert run_locks.try_shared(7) is True
        assert run_locks.try_exclusive(7) is True
        run_locks.unlock(7, shared=True)
    assert fake.calls == [(7, FakeFcntl.LOCK_SH | FakeFcntl.LOCK_NB), (7, FakeFcntl.LOCK_EX | FakeFcntl.LOCK_NB),
                          (7, FakeFcntl.LOCK_UN)]


@pytest.mark.parametrize('code', [errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES])
def test_posix_busy_is_false(code):
    with posix(FakeFcntl(OSError(code, 'busy'))):
        assert run_locks.try_shared(7) is False
        assert run_locks.try_exclusive(7) is False


def test_posix_unexpected_error_raises():
    with posix(FakeFcntl(OSError(errno.EBADF, 'bad'))):
        with pytest.raises(run_locks.LockError, match='Fix:'):
            run_locks.try_shared(7)
        with pytest.raises(run_locks.LockError, match='Fix:'):
            run_locks.try_exclusive(7)


def test_posix_slotset_miss_releases_with_lock_un(slots):
    class Busy(FakeFcntl):
        def flock(self, fd, operation):
            super().flock(fd, operation)
            if operation & self.LOCK_EX and len([c for c in self.calls if c[1] & self.LOCK_EX]) == 2:
                raise BlockingIOError(errno.EAGAIN, 'busy')

    fake = Busy()
    with posix(fake), SlotSet(slots, 3) as s:
        assert s.try_take(3) is None
        first_fd = s._fds[0]
    assert (first_fd, FakeFcntl.LOCK_UN) in fake.calls


@windows_only
def test_unexpected_windows_error_raises(slots):
    fd = run_locks.open_lock_file(slots / 'probe')
    try:
        with mock.patch.object(run_locks, '_kernel32') as kernel, \
                mock.patch.object(run_locks.ctypes, 'get_last_error', return_value=5):
            kernel.LockFileEx.return_value = 0
            with pytest.raises(run_locks.LockError, match='winerror 5'):
                run_locks.try_shared(fd)
        with mock.patch.object(run_locks.msvcrt, 'locking', side_effect=OSError(errno.EBADF, 'bad')):
            with pytest.raises(run_locks.LockError, match='Fix:'):
                run_locks.try_exclusive(fd)
    finally:
        os.close(fd)


def test_open_lock_file_problem_is_a_lock_error_with_a_fix(tmp_path):
    with pytest.raises(run_locks.LockError, match='Fix:'):
        run_locks.open_lock_file(tmp_path / 'missing' / 'x', create=False)


# ------------------------------------------------------------------------------------------------ R1 m3 and marker sweep

def test_m3_planted_folder_at_the_highest_number_does_not_hide_new_tickets(slots):
    slots.mkdir(parents=True)
    (slots / 'ticket-999999999999.lock').mkdir()
    with Ticket.create(slots) as ticket:
        with admission(slots):
            listed = [t.seq for t in live_tickets(slots)]
        assert ticket.seq in listed, f'NEW TICKET HIDDEN: seq {ticket.seq} not in {listed}'
        assert ticket.seq == 1
    assert (slots / 'ticket-999999999999.lock').is_dir()


def test_m3_dead_file_at_the_highest_number_is_cleaned_and_numbering_goes_on(slots):
    slots.mkdir(parents=True)
    (slots / 'ticket-999999999999.lock').write_text('{}')  # never locked: dead
    with Ticket.create(slots) as ticket:
        assert ticket.seq == 1
    assert not (slots / 'ticket-999999999999.lock').exists()


def test_m3_live_ticket_at_the_highest_number_fails_closed(slots):
    slots.mkdir(parents=True)
    fd = run_locks.open_lock_file(slots / 'ticket-999999999999.lock')
    try:
        assert run_locks.try_exclusive(fd)
        with pytest.raises(run_locks.LockError) as caught:
            Ticket.create(slots)
        assert 'limit' in str(caught.value) and 'Fix:' in str(caught.value)
    finally:
        os.close(fd)


def test_m3_longer_ticket_names_still_count(slots):
    slots.mkdir(parents=True)
    fd = run_locks.open_lock_file(slots / 'ticket-0000000000005.lock')  # 13 digits
    try:
        assert run_locks.try_exclusive(fd)
        with admission(slots):
            assert [t.seq for t in live_tickets(slots)] == [5]
    finally:
        os.close(fd)


def test_m3_huge_counter_is_garbage(slots):
    with Ticket.create(slots):
        pass
    with open(slots / run_locks.ADMISSION_FILE, 'r+b') as handle:
        handle.seek(run_locks.COUNTER_OFFSET)
        handle.write(b'%020d' % (10 ** 15))
    with Ticket.create(slots) as ticket:
        assert ticket.seq == 1


def old_marker(slots, name, age=60.0):
    path = slots / name
    path.write_text('')
    past = time.time() - age
    os.utime(path, (past, past))
    return path


def test_sweep_removes_only_old_unlocked_regular_markers(slots):
    slots.mkdir(parents=True)
    stale = old_marker(slots, 'held-111.lock')
    young = old_marker(slots, 'held-222.lock', age=0.0)
    locked = old_marker(slots, 'held-333.lock')
    (slots / 'held-444.lock').mkdir()
    other = old_marker(slots, 'notes-555.lock')
    fd = run_locks.open_lock_file(locked)
    try:
        assert run_locks.try_exclusive(fd)
        with admission(slots):
            removed = run_locks.sweep_markers(slots)
    finally:
        os.close(fd)
    assert removed == ['held-111.lock'] and not stale.exists()
    assert young.exists() and locked.exists() and (slots / 'held-444.lock').is_dir() and other.exists()


def test_sweep_needs_the_admission_lock(slots):
    slots.mkdir(parents=True)
    with pytest.raises(RuntimeError):
        run_locks.sweep_markers(slots)


# ------------------------------------------------------------------------------------------------ boundaries (round 1)

def _info_of_json_size(size):
    info = {'x': 'y' * (size - len('{"x":""}'))}
    assert len(json.dumps(info, separators=(',', ':')).encode('utf-8')) == size
    return info


def test_ticket_info_of_exactly_the_limit_is_accepted_and_read_back_one_more_byte_is_refused(slots):
    # Mutants `len(payload) > INFO_READ_MAX` -> `>=` and `len(raw) <= INFO_READ_MAX` -> `<`.
    info = _info_of_json_size(run_locks.INFO_READ_MAX)
    with Ticket.create(slots, info=info):
        with admission(slots):
            assert [t.info for t in live_tickets(slots)] == [info]
    for size, expected in ((run_locks.INFO_READ_MAX, True), (run_locks.INFO_READ_MAX + 1, False)):
        wanted = _info_of_json_size(size)
        fd = run_locks.open_lock_file(slots / 'probe')  # the reader itself, on bytes written by anyone
        try:
            os.ftruncate(fd, 0)
            os.write(fd, b'\0' + json.dumps(wanted, separators=(',', ':')).encode('utf-8'))
            assert run_locks._read_info(fd) == (wanted if expected else {})
        finally:
            os.close(fd)
    with pytest.raises(ValueError, match='limit is 4096'):
        Ticket.create(slots, info=_info_of_json_size(run_locks.INFO_READ_MAX + 1))


def test_admission_gives_up_when_the_time_is_exactly_up(slots):
    # Mutant `monotonic() >= deadline` -> `>`: at the deadline the wait ends at once, without one more sleep.
    fd = run_locks.open_lock_file(slots / run_locks.ADMISSION_FILE)
    try:
        assert run_locks.try_exclusive(fd)
        clock = iter([100.0, 100.0])  # the deadline is 100 + 0; the first check reads exactly 100
        slept = []
        with mock.patch.object(run_locks.time, 'monotonic', lambda: next(clock)), \
                mock.patch.object(run_locks.time, 'sleep', slept.append):
            with pytest.raises(run_locks.AdmissionTimeout):
                with admission(slots, timeout=0):
                    pass
        assert slept == []
    finally:
        os.close(fd)
