"""run_admission: FIFO head, fairness rule, CPU slots, RAM admission, timeouts and release.

Real subprocess holders where order or exclusion matters; in-process runs where only the decision is checked."""
import hashlib
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[2]
HOOKS = PLUGIN / 'hooks'
sys.path.insert(0, str(HOOKS))
import orion_run  # noqa: E402
import run_admission  # noqa: E402
import run_locks  # noqa: E402
import run_slots  # noqa: E402
from run_admission import Demand, acquire_slots  # noqa: E402

PYTHON = getattr(sys, '_base_executable', sys.executable)  # a venv launcher would leave the real holder alive on kill
IS_WINDOWS = os.name == 'nt'
ONE_POLL_S = orion_run.POLL_S
FAST_POLL_S = 0.05

HOLDER = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[2])
import orion_run, run_admission, run_locks, run_slots
mode, spec = sys.argv[1], json.loads(sys.argv[3])
keep = []
if mode == 'acquire':
    settings = run_slots.Settings('slots', spec['count'], spec.get('margin', 0.0))
    weight = run_slots.Weight(spec['cpu'], spec.get('ram', 0.0), spec.get('exclusive', False), False, 'test')
    free = spec.get('ram_free')
    try:
        with run_admission.acquire_slots(weight, settings, spec['label'], spec.get('wait', 20), spec.get('poll', 0.05),
                                         sys.stderr, ram_reader=lambda: free):
            print('admitted', time.time(), flush=True)
            time.sleep(spec.get('hold', 120))
    except orion_run.LockTimeout:
        print('timeout', time.time(), flush=True)
        sys.exit(0)
    print('released', time.time(), flush=True)
    sys.exit(0)
elif mode == 'ticket':
    t = run_locks.Ticket.create(run_locks.slots_dir(), info=spec.get('info'))
    if 'raw' in spec:
        os.lseek(t._fd, run_locks.INFO_OFFSET, os.SEEK_SET)
        os.write(t._fd, spec['raw'].encode('latin-1'))
        os.ftruncate(t._fd, run_locks.INFO_OFFSET + len(spec['raw']))
    keep.append(t)
    print('ticket', t.seq, flush=True)
elif mode == 'old':
    try:
        ctx = orion_run.heavy_lock('old-version', 'old command', wait_max_s=0, stream=open(os.devnull, 'w'))
        ctx.__enter__()
    except orion_run.LockTimeout:
        print('busy', flush=True)
        sys.exit(0)
    keep.append(ctx)
    print('held', flush=True)
elif mode == 'admission':
    ctx = run_locks.admission(run_locks.slots_dir())
    ctx.__enter__()
    keep.append(ctx)
    print('held', flush=True)
time.sleep(120)
'''


class Holder:
    """A subprocess with a thread that collects its stdout lines as (wall time, words)."""

    def __init__(self, mode, spec):
        self.proc = subprocess.Popen([PYTHON, '-I', '-c', HOLDER, mode, str(HOOKS), json.dumps(spec)],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.lines = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put((time.time(), line.split()))

    def next(self, timeout=10.0):
        try:
            return self.lines.get(timeout=timeout)[1]
        except queue.Empty:
            raise AssertionError(f'holder printed nothing in {timeout} s') from None

    def quiet_for(self, seconds):
        """True if the holder printed nothing for `seconds`."""
        try:
            self.lines.put(self.lines.get(timeout=seconds))
        except queue.Empty:
            return True
        return False


@pytest.fixture
def holders():
    started = []

    def start(mode, spec=None):
        holder = Holder(mode, spec or {})
        started.append(holder)
        return holder

    yield start
    for holder in started:
        if holder.proc.poll() is None:
            holder.proc.kill()
        holder.proc.wait(timeout=10)
        holder.proc.stderr.close()


def settings(count=12, margin=0.0):
    return run_slots.Settings('slots', count, margin)


def weight(cpu, ram=0.0, exclusive=False):
    return run_slots.Weight(cpu, ram, exclusive, False, 'test')


def no_ram():
    return None


def acquire(cpu, count=12, ram=0.0, exclusive=False, wait=0, poll=FAST_POLL_S, stream=None, reader=no_ram,
            margin=0.0, **kwargs):
    return acquire_slots(weight(cpu, ram, exclusive), settings(count, margin), 'in-process', wait, poll,
                         stream if stream is not None else io.StringIO(), ram_reader=reader, **kwargs)


def refused(cpu, **kwargs):
    """The LockTimeout text of a one-try acquire that must not start."""
    with pytest.raises(orion_run.LockTimeout) as caught:
        with acquire(cpu, **kwargs):
            pass
    return str(caught.value)


def tickets_on_disk():
    return sorted(run_locks.slots_dir().glob('ticket-*.lock'))


def wait_until(predicate, timeout=10.0):
    end = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < end, 'condition not reached'
        time.sleep(0.01)


def legacy_free_for_exclusive():
    fd = run_locks.open_lock_file(run_locks.lock_path())
    try:
        ok = run_locks.try_exclusive(fd)
        if ok:
            run_locks.unlock(fd)
        return ok
    finally:
        os.close(fd)


def all_slots_free(count=12):
    with run_locks.SlotSet(run_locks.slots_dir(), count) as slots:
        return slots.try_take(count) is not None


class Background:
    """An in-process acquire in a thread; records when it was admitted."""

    def __init__(self, **kwargs):
        self.stream = io.StringIO()
        self.admitted = None
        self.error = None
        self.release = threading.Event()
        self.thread = threading.Thread(target=self._run, kwargs=kwargs, daemon=True)
        self.thread.start()

    def _run(self, **kwargs):
        try:
            with acquire(stream=self.stream, **kwargs):
                self.admitted = time.monotonic()
                self.release.wait(10)
        except BaseException as error:  # noqa: BLE001 - reported to the test
            self.error = error

    def finish(self):
        self.release.set()
        self.thread.join(10)
        assert self.error is None, self.error


# ------------------------------------------------------------------------------------------------ AC-2

def test_ac2_three_four_slot_runs_overlap_and_a_fourth_waits(holders):
    runs = [holders('acquire', {'count': 12, 'cpu': 4, 'label': f'run{i}'}) for i in range(3)]
    admitted = [float(run.next()[1]) for run in runs]
    assert all(run.proc.poll() is None for run in runs)
    overlap_from = max(admitted)
    text = refused(4)
    overlap = time.time() - overlap_from
    assert all(run.proc.poll() is None for run in runs), 'the three runs must still be running together'
    assert overlap > 0
    assert 'CPU slots: 0 of 12 free, 4 needed' in text
    runs[0].proc.kill()
    began = time.monotonic()
    with acquire(4, wait=5):
        started_after = time.monotonic() - began
    assert started_after < ONE_POLL_S
    print(f'AC-2: three 4-slot runs overlapped >= {overlap:.3f} s; the fourth started {started_after:.3f} s '
          f'after a kill')


def test_slot_message_names_free_and_needed(holders):
    nine = holders('acquire', {'count': 12, 'cpu': 9, 'label': 'nine'})
    assert nine.next()[0] == 'admitted'
    assert 'CPU slots: 3 of 12 free, 4 needed' in refused(4)
    with acquire(3):
        pass


def test_a_waiter_holds_nothing_between_tries():
    """A miss after the shared legacy lock was taken releases it: a waiting run never keeps an exclusive run out."""
    with run_locks.SlotSet(run_locks.slots_dir(), 12) as taken:
        assert taken.try_take(12) is not None
        waiting = Background(cpu=1, wait=10, poll=0.3)
        wait_until(lambda: 'CPU slots: 0 of 12 free' in waiting.stream.getvalue())
        free_seen = []
        for _ in range(10):
            free_seen.append(legacy_free_for_exclusive())
            time.sleep(0.02)
        assert any(free_seen), 'the waiter kept the shared legacy lock between tries'
    wait_until(lambda: waiting.admitted is not None or waiting.error is not None, timeout=5)
    waiting.finish()


# ------------------------------------------------------------------------------------------------ AC-3

def test_ac3_exclusive_is_not_overtaken_and_starts_when_earlier_runs_end(holders):
    small = [holders('acquire', {'count': 12, 'cpu': 4, 'label': f'small{i}'}) for i in range(2)]
    for run in small:
        assert run.next()[0] == 'admitted'
    full = holders('acquire', {'count': 12, 'cpu': 12, 'exclusive': True, 'label': 'full-suite', 'hold': 0.3})
    wait_until(lambda: len(tickets_on_disk()) == 1)
    later = holders('acquire', {'count': 12, 'cpu': 2, 'label': 'later-small', 'hold': 0.05})
    wait_until(lambda: len(tickets_on_disk()) == 2)
    assert later.quiet_for(0.5), 'a later run started before the queued exclusive run (4 slots were free)'
    assert full.quiet_for(0.0)
    killed_at = time.time()
    for run in small:
        run.proc.kill()
    words = full.next()
    assert words[0] == 'admitted'
    full_admitted = float(words[1])
    full_released = float(full.next()[1])
    words = later.next()
    assert words[0] == 'admitted'
    later_admitted = float(words[1])
    assert later_admitted >= full_released, 'the later run overlapped the exclusive run'
    assert full_admitted - killed_at < ONE_POLL_S
    print(f'AC-3: exclusive started {full_admitted - killed_at:.3f} s after the small runs ended; the later run '
          f'started {later_admitted - full_released:.3f} s after the exclusive run released')


# ------------------------------------------------------------------------------------------------ fairness rule

def test_later_run_starts_beside_a_shared_head_only_while_the_head_still_fits(holders):
    head = holders('ticket', {'info': {'cpu': 4, 'ram_gb': 0.0, 'exclusive': False, 'label': 'head-run', 'pid': 1}})
    assert head.next()[0] == 'ticket'
    text = refused(9)  # 12 free - 9 = 3 < 4
    assert "behind 'head-run' (head of the queue, needs 4 slots" in text
    with acquire(8):  # 12 free - 8 = 4 >= 4: starts beside the head
        assert tickets_on_disk() and len(tickets_on_disk()) == 1, 'my ticket is dropped once admitted'
        assert "behind 'head-run'" in refused(1)  # 4 free - 1 = 3 < 4
    with acquire(1):  # the head would still fit with 11 free
        pass


def test_fairness_counts_the_ram_the_head_needs(holders):
    head = holders('ticket', {'info': {'cpu': 1, 'ram_gb': 3.0, 'exclusive': False, 'label': 'head-run', 'pid': 1}})
    assert head.next()[0] == 'ticket'
    # 10 GB free, margin 2: I need 6 + 2 and fit, but 10 - 6 = 4 < 3 + 2 for the head.
    assert "behind 'head-run'" in refused(1, ram=6.0, margin=2.0, reader=lambda: 10.0)
    with acquire(1, ram=5.0, margin=2.0, reader=lambda: 10.0):  # 10 - 5 = 5 >= 3 + 2
        pass


def test_exclusive_head_blocks_every_later_start(holders):
    head = holders('ticket', {'info': {'cpu': 12, 'ram_gb': 0.0, 'exclusive': True, 'label': 'big', 'pid': 1}})
    assert head.next()[0] == 'ticket'
    assert "behind 'big' (head of the queue, needs the machine alone)" in refused(1)
    assert "behind 'big'" in refused(12, exclusive=True)


@pytest.mark.parametrize('spec', [{'info': {}}, {'info': {}, 'raw': '{not json'},
                                  {'info': {'cpu': '4', 'ram_gb': 0, 'exclusive': False}},
                                  {'info': {'cpu': 4, 'ram_gb': float('nan'), 'exclusive': False}},
                                  {'info': {'cpu': 4, 'ram_gb': 0, 'exclusive': 'no'}}])
def test_bad_ticket_info_is_an_exclusive_head(holders, spec):
    head = holders('ticket', spec)
    assert head.next()[0] == 'ticket'
    assert 'needs the machine alone' in refused(1)


@pytest.mark.parametrize('info, expected', [
    ({'cpu': 4, 'ram_gb': 2, 'exclusive': False, 'label': 'a'}, Demand(4, 2.0, False, 'a')),
    ({'cpu': 13, 'ram_gb': 2, 'exclusive': False, 'label': 'a'}, Demand(12, 2.0, True, 'a')),
    ({'cpu': 0, 'ram_gb': 2, 'exclusive': False, 'label': 'a'}, Demand(12, 2.0, True, 'a')),
    ({'cpu': True, 'ram_gb': 2, 'exclusive': False, 'label': 'a'}, Demand(12, 2.0, True, 'a')),
    ({'cpu': 4, 'ram_gb': -1, 'exclusive': False, 'label': 'a'}, Demand(12, 0.0, True, 'a')),
    ({'cpu': 4, 'ram_gb': float('inf'), 'exclusive': False}, Demand(12, 0.0, True, 'a run with an unreadable ticket')),
    ({'cpu': 4, 'ram_gb': 1, 'exclusive': False, 'label': 'x\x1b[2Jy'}, Demand(4, 1.0, False, 'x?[2Jy')),
    ([], Demand(12, 0.0, True, 'a run with an unreadable ticket')),
])
def test_demand_from_info(info, expected):
    assert run_admission.demand_from_info(info, 12) == expected


def test_head_blocks_rule_boundaries():
    head = Demand(4, 3.0, False, 'h')
    assert not run_admission.head_blocks(Demand(8, 0, False, 'm'), head, 12, None, 2.0)
    assert run_admission.head_blocks(Demand(9, 0, False, 'm'), head, 12, None, 2.0)
    assert not run_admission.head_blocks(Demand(1, 5.0, False, 'm'), head, 12, 10.0, 2.0)
    assert run_admission.head_blocks(Demand(1, 5.01, False, 'm'), head, 12, 10.0, 2.0)
    assert run_admission.head_blocks(Demand(1, 0, False, 'm'), Demand(12, 0, True, 'h'), 12, None, 0)
    assert run_admission.head_blocks(Demand(1, 0, False, 'm'), Demand(1, 0, True, 'h'), 12, None, 0)
    assert run_admission.head_blocks(Demand(12, 0, True, 'm'), head, 12, None, 0)


def test_out_of_budget_weight_runs_exclusive():
    with acquire(20, count=4):
        fd = run_locks.open_lock_file(run_locks.lock_path())
        try:
            assert not run_locks.try_shared(fd), 'a weight above the budget must hold the legacy lock exclusively'
        finally:
            os.close(fd)
    assert legacy_free_for_exclusive()


# ------------------------------------------------------------------------------------------------ AC-4 (old version)

def test_old_version_holder_blocks_shared_and_exclusive(holders):
    old = holders('old')
    assert old.next() == ['held']
    text = refused(1)
    assert 'held exclusively by pid' in text and "label 'old-version'" in text
    assert 'an exclusive run needs the machine alone' in refused(12, exclusive=True)
    assert not tickets_on_disk()


@pytest.mark.parametrize('exclusive', [False, True])
def test_old_version_cannot_start_beside_a_slots_run(holders, exclusive):
    with acquire(12 if exclusive else 1, exclusive=exclusive):
        assert holders('old').next() == ['busy']
    assert holders('old').next() == ['held']


# ------------------------------------------------------------------------------------------------ AC-5

def test_ac5_killed_waiter_ticket_stops_blocking(holders):
    head = holders('ticket', {'info': {'cpu': 12, 'ram_gb': 0, 'exclusive': True, 'label': 'waiter', 'pid': 1}})
    assert head.next()[0] == 'ticket'
    waiting = Background(cpu=1, wait=10, poll=0.1)
    wait_until(lambda: 'waiting for resources' in waiting.stream.getvalue())
    killed = time.monotonic()
    head.proc.kill()
    wait_until(lambda: waiting.admitted is not None or waiting.error is not None, timeout=5)
    waiting.finish()
    delay = waiting.admitted - killed
    assert delay < ONE_POLL_S
    assert not tickets_on_disk(), 'the dead ticket is removed and mine is dropped'
    print(f'AC-5: started {delay:.3f} s after the waiter ahead was killed (poll 0.1 s)')


def test_ac5_killed_holder_frees_within_one_poll(holders):
    big = holders('acquire', {'count': 12, 'cpu': 12, 'exclusive': True, 'label': 'holder'})
    assert big.next()[0] == 'admitted'
    waiting = Background(cpu=2, wait=10, poll=0.1)
    wait_until(lambda: 'waiting for resources' in waiting.stream.getvalue())
    killed = time.monotonic()
    big.proc.kill()
    wait_until(lambda: waiting.admitted is not None or waiting.error is not None, timeout=5)
    waiting.finish()
    delay = waiting.admitted - killed
    assert delay < ONE_POLL_S
    print(f'AC-5: started {delay:.3f} s after the holder was killed (poll 0.1 s)')


# ------------------------------------------------------------------------------------------------ AC-6 (RAM)

def test_ac6_waits_with_ram_numbers_and_starts_when_ram_frees():
    freed = threading.Event()
    waiting = Background(cpu=1, ram=2.0, margin=2.0, wait=10, poll=0.05, reader=lambda: 10.0 if freed.is_set() else 3.0)
    wait_until(lambda: 'waiting for resources' in waiting.stream.getvalue())
    assert waiting.admitted is None
    text = waiting.stream.getvalue()
    assert 'RAM: 3.0 GB free (after 0.0 GB declared by runs started in the last 30 s), 4.0 GB needed ' \
           '(2 GB declared + 2 GB margin)' in text
    freed.set()
    wait_until(lambda: waiting.admitted is not None or waiting.error is not None, timeout=5)
    waiting.finish()


def test_exclusive_run_skips_the_ram_check():
    """An exclusive run is alone, so slots must not make it wait longer than serial: no RAM wait, and no reader call."""
    calls = []

    def reader():
        calls.append(1)
        return 0.5

    with acquire(12, exclusive=True, ram=6.0, margin=2.0, reader=reader):
        pass
    assert calls == [], 'an exclusive run must not read the RAM'
    text = refused(1, ram=6.0, margin=2.0, reader=reader)  # a shared run keeps the check
    assert 'RAM:' in text and calls


def test_recent_admission_is_subtracted_for_30_seconds():
    reader = lambda: 7.0  # noqa: E731
    with acquire(1, ram=3.0, margin=2.0, reader=reader):  # 7 >= 3 + 2
        pass
    text = refused(1, ram=3.0, margin=2.0, reader=reader)  # 7 - 3 recent = 4 < 5
    assert 'RAM: 4.0 GB free (after 3.0 GB declared by runs started in the last 30 s), 5.0 GB needed' in text
    path = run_locks.slots_dir() / run_admission.RECENT_FILE
    entries = json.loads(path.read_text(encoding='utf-8'))
    assert [e['pid'] for e in entries] == [os.getpid()] and entries[0]['ram_gb'] == 3.0
    for entry in entries:
        entry['at'] -= run_admission.RECENT_WINDOW_S + 1
    path.write_text(json.dumps(entries), encoding='utf-8')
    with acquire(1, ram=3.0, margin=2.0, reader=reader):  # the entry is older than the window
        pass


@pytest.mark.parametrize('content', [b'{not json', b'{"a": 1}', b'[1, "x", {"ram_gb": "3", "at": 0}]', b'x' * 70000])
def test_recent_garbage_reads_empty_and_is_rewritten(content):
    directory = run_locks.slots_dir()
    run_locks.ensure_dir(directory)
    (directory / run_admission.RECENT_FILE).write_bytes(content)
    assert run_admission.load_recent(directory, time.time()) == []
    with acquire(1, ram=1.0, reader=lambda: 100.0):
        pass
    entries = json.loads((directory / run_admission.RECENT_FILE).read_text(encoding='utf-8'))
    assert len(entries) == 1 and entries[0]['ram_gb'] == 1.0


def test_recent_entries_outside_the_window_or_invalid_are_dropped():
    directory = run_locks.slots_dir()
    run_locks.ensure_dir(directory)
    now = 1_000_000.0
    entries = [{'pid': 1, 'ram_gb': 1, 'at': now - 5}, {'pid': 2, 'ram_gb': 1, 'at': now + 60},
               {'pid': 3, 'ram_gb': 1, 'at': now - 31}, {'pid': 4, 'ram_gb': -1, 'at': now},
               {'pid': 5, 'ram_gb': float('inf'), 'at': now}, {'pid': 6, 'ram_gb': 2, 'at': True}]
    (directory / run_admission.RECENT_FILE).write_text(json.dumps(entries), encoding='utf-8')
    assert run_admission.load_recent(directory, now) == [{'pid': 1, 'ram_gb': 1.0, 'at': now - 5}]


@pytest.mark.skipif(not hasattr(os, 'link'), reason='needs hard links')
def test_recent_write_does_not_follow_planted_temp(tmp_path):
    directory = run_locks.slots_dir()
    run_locks.ensure_dir(directory)
    victim = directory / 'victim.txt'
    victim.write_text('keep me', encoding='utf-8')
    digest = hashlib.sha256(victim.read_bytes()).hexdigest()
    os.link(str(victim), str(directory / f'.{run_admission.RECENT_FILE}.{os.getpid()}.tmp'))
    run_admission.write_recent(directory, [{'pid': 1, 'ram_gb': 1.0, 'at': 1.0}])
    assert hashlib.sha256(victim.read_bytes()).hexdigest() == digest
    assert json.loads((directory / run_admission.RECENT_FILE).read_text(encoding='utf-8'))[0]['pid'] == 1


@pytest.mark.parametrize('reader', [lambda: float('nan'), lambda: -1.0, lambda: 'many', lambda: 1 / 0, no_ram])
def test_bad_ram_reading_skips_check_with_one_note(reader):
    stream = io.StringIO()
    with acquire(1, ram=50.0, margin=2.0, reader=reader, stream=stream):
        pass
    assert stream.getvalue().count('cannot read the free RAM') == 1
    assert 'the RAM check is skipped' in stream.getvalue()


def test_parse_meminfo():
    text = 'MemTotal:       16000000 kB\nMemFree:  100 kB\nMemAvailable:    8388608 kB\n'
    assert run_admission.parse_meminfo(text) == 8.0
    assert run_admission.parse_meminfo('MemFree: 100 kB\n') is None
    assert run_admission.parse_meminfo('MemAvailable: lots\n') is None
    assert run_admission.parse_meminfo('MemAvailable: 1048576 MB\n') is None


def test_this_machine_reader_gives_a_positive_number_or_none():
    value = run_admission.read_available_ram_gb()
    if IS_WINDOWS or sys.platform.startswith('linux'):
        assert isinstance(value, float) and value > 0
    else:
        assert value is None


# ------------------------------------------------------------------------------------------------ timeout and messages

def test_wait_max_zero_is_one_try_with_one_message(holders):
    head = holders('ticket', {'info': {'cpu': 12, 'ram_gb': 0, 'exclusive': True, 'label': 'big', 'pid': 1}})
    assert head.next()[0] == 'ticket'
    stream = io.StringIO()
    began = time.monotonic()
    text = refused(1, wait=0, poll=5.0, stream=stream)
    assert time.monotonic() - began < 1.0
    assert stream.getvalue().count('waiting for resources') == 1
    assert text.startswith('orion-run: gave up after 0 min waiting for resources: behind') and 'Fix:' in text
    assert len(tickets_on_disk()) == 1, 'only the head ticket remains; mine is removed'


def test_timeout_after_wait_max(holders):
    head = holders('ticket', {'info': {'cpu': 12, 'ram_gb': 0, 'exclusive': True, 'label': 'big', 'pid': 1}})
    assert head.next()[0] == 'ticket'
    began = time.monotonic()
    text = refused(1, wait=0.5, poll=0.1)
    elapsed = time.monotonic() - began
    assert 0.5 <= elapsed < 1.5
    assert 'gave up after' in text and 'larger --wait-max' in text


def test_messages_once_then_at_most_every_30_seconds(monkeypatch, holders):
    head = holders('ticket', {'info': {'cpu': 12, 'ram_gb': 0, 'exclusive': True, 'label': 'big', 'pid': 1}})
    assert head.next()[0] == 'ticket'
    now = [0.0]
    monkeypatch.setattr(run_admission.time, 'sleep', lambda s: now.__setitem__(0, now[0] + s))
    stream = io.StringIO()
    with pytest.raises(orion_run.LockTimeout):
        with acquire(1, wait=100, poll=5.0, stream=stream, clock=lambda: now[0]):
            pass
    assert stream.getvalue().count('waiting for resources') == 4  # at 0, 30, 60 and 90 s of a 100-s wait
    assert now[0] == pytest.approx(100.0)


def test_busy_admission_is_a_miss_then_timeout(holders):
    busy = holders('admission')
    assert busy.next() == ['held']
    began = time.monotonic()
    text = refused(1, wait=0.3, poll=0.1)
    assert time.monotonic() - began < 2.0
    assert 'admission lock' in text and 'is busy' in text


# ------------------------------------------------------------------------------------------------ release

def test_release_on_exception():
    with pytest.raises(ValueError):
        with acquire(3):
            assert not tickets_on_disk()
            raise ValueError('the command failed')
    assert legacy_free_for_exclusive() and all_slots_free() and not tickets_on_disk()
    with pytest.raises(ValueError):
        with acquire(12, exclusive=True):
            raise ValueError('the command failed')
    assert legacy_free_for_exclusive()


def test_release_on_keyboard_interrupt_while_waiting():
    def reader():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        with acquire(2, wait=5, reader=reader):
            pass
    assert legacy_free_for_exclusive() and all_slots_free() and not tickets_on_disk()
    with run_locks.admission(run_locks.slots_dir(), timeout=0.1):
        pass  # the admission lock was released too


def test_unusable_slots_folder_is_a_lock_error(monkeypatch, tmp_path):
    blocker = tmp_path / 'file'
    blocker.write_text('x', encoding='utf-8')
    monkeypatch.setenv(run_locks.LOCK_ENV, str(blocker / 'heavy-run.lock'))
    with pytest.raises(orion_run.LockError) as caught:
        with acquire(1):
            pass
    assert 'Fix:' in str(caught.value)


def test_invalid_budget_is_rejected():
    with pytest.raises(ValueError):
        with acquire_slots(weight(1), settings(count=0), 'x', 0, 0.1, io.StringIO(), ram_reader=no_ram):
            pass


# ------------------------------------------------------------------------------------------------ boundaries (round 1)

def test_budget_of_one_admits_one_slot_run_and_a_second_waits():
    # Mutant `count < 1` -> `count <= 1`: the default budget on a 1-2 CPU machine must still work.
    with acquire(1, count=1):
        assert 'CPU slots' in refused(1, count=1)
    with acquire(1, count=1):  # and it frees up again
        pass


def _recent_file_with_size(directory, size, now):
    run_locks.ensure_dir(directory)
    body = json.dumps([{'pid': 1, 'ram_gb': 1.0, 'at': now - 1}]).encode('utf-8')
    assert len(body) <= size
    (directory / run_admission.RECENT_FILE).write_bytes(body + b' ' * (size - len(body)))


def test_recent_file_is_read_at_exactly_the_limit_and_dropped_above_it():
    # Mutant `len(raw) <= RECENT_READ_MAX` -> `<`: a valid file of exactly 65536 bytes is still read.
    directory = run_locks.slots_dir()
    now = 1_000_000.0
    _recent_file_with_size(directory, run_admission.RECENT_READ_MAX, now)
    assert run_admission.load_recent(directory, now) == [{'pid': 1, 'ram_gb': 1.0, 'at': now - 1}]
    _recent_file_with_size(directory, run_admission.RECENT_READ_MAX + 1, now)
    assert run_admission.load_recent(directory, now) == []


def test_ticket_removed_by_hand_puts_every_other_ticket_ahead(monkeypatch):
    # My ticket is missing from the listing: a ticket with a HIGHER number still counts as ahead of me (safe side),
    # so a shared run waits behind an exclusive head instead of starting. (The `<` in `t.seq < self.ticket.seq` of the
    # listed branch is an equivalent mutant: `others` never holds my own number.)
    real = run_locks.live_tickets

    def without_me(directory):
        mine = real(directory)
        stranger = run_locks.TicketInfo(mine[-1].seq + 5, mine[-1].path, {'exclusive': True, 'label': 'stranger'})
        return [stranger]

    monkeypatch.setattr(run_locks, 'live_tickets', without_me)
    text = refused(1)
    assert "behind 'stranger'" in text


# ------------------------------------------------------------------------------------------------ wait causes (wait_by)

class FakeTime:
    """An injected clock that time.sleep moves forward, so a wait of many seconds takes none."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        monkeypatch.setattr(run_admission.time, 'sleep', self.advance)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def fake_time(monkeypatch):
    return FakeTime(monkeypatch)


def declare_recent(ram_gb):
    """Another run admitted just now that declared `ram_gb`."""
    run_locks.ensure_dir(run_locks.slots_dir())
    run_admission.write_recent(run_locks.slots_dir(), [{'pid': 1, 'ram_gb': ram_gb, 'at': time.time()}])


def waited(cpu=1, expect=None, **kwargs):
    """The wait_by of one acquire; `expect` is the exception that must end it (None: it is admitted)."""
    wait_by = {}
    if expect is None:
        with acquire(cpu, wait_by=wait_by, **kwargs):
            pass
    else:
        with pytest.raises(expect):
            with acquire(cpu, wait_by=wait_by, **kwargs):
                pass
    return wait_by


TIMED_OUT = {'expect': orion_run.LockTimeout, 'wait': 10, 'poll': 4.0}  # tries at 0, 4, 8 and 10 s


def test_wait_by_ram_when_the_live_reading_alone_is_too_low(fake_time):
    declare_recent(3.0)  # both are short: the live reading decides
    assert waited(ram=3.0, margin=2.0, reader=lambda: 4.9, clock=fake_time, **TIMED_OUT) == {'ram': 10.0}


@pytest.mark.parametrize('live', [5.0, 7.0], ids=['exactly enough', 'more than enough'])
def test_wait_by_ram_recent_when_only_the_reservation_blocks(fake_time, live):
    declare_recent(3.0)
    assert waited(ram=3.0, margin=2.0, reader=lambda: live, clock=fake_time, **TIMED_OUT) == {'ram_recent': 10.0}


def test_wait_by_cpu(fake_time):
    with run_locks.SlotSet(run_locks.slots_dir(), 12) as taken:
        assert taken.try_take(12) is not None
        assert waited(clock=fake_time, **TIMED_OUT) == {'cpu': 10.0}


def test_wait_by_cpu_when_the_slots_go_between_the_count_and_the_take(fake_time, monkeypatch):
    monkeypatch.setattr(run_locks.SlotSet, 'try_take', lambda self, k: None)
    assert waited(clock=fake_time, **TIMED_OUT) == {'cpu': 10.0}


@pytest.mark.parametrize('head, cpu', [({'cpu': 12, 'ram_gb': 0, 'exclusive': True}, 1),
                                       ({'cpu': 4, 'ram_gb': 0, 'exclusive': False}, 9)],
                         ids=['exclusive head', 'shared head'])
def test_wait_by_queue(fake_time, holders, head, cpu):
    assert holders('ticket', {'info': {**head, 'label': 'head', 'pid': 1}}).next()[0] == 'ticket'
    assert waited(cpu, clock=fake_time, **TIMED_OUT) == {'queue': 10.0}


@pytest.mark.parametrize('exclusive', [False, True])
def test_wait_by_lock(fake_time, holders, exclusive):
    assert holders('old').next() == ['held']
    assert waited(exclusive=exclusive, clock=fake_time, **TIMED_OUT) == {'lock': 10.0}


def busy_admission(monkeypatch, fake_time, error, times=1):
    """The first `times` admission sections block 10 s and then raise `error`; later ones are the real thing."""
    real, left = run_locks.admission, [times]

    def admission(directory, timeout):
        if left[0]:
            left[0] -= 1
            fake_time.advance(10.0)
            raise error
        return real(directory, timeout=timeout)

    monkeypatch.setattr(run_locks, 'admission', admission)


def test_wait_by_admission_counts_the_blocked_try_and_the_pause(fake_time, monkeypatch):
    busy_admission(monkeypatch, fake_time, run_locks.AdmissionTimeout('busy'), times=2)
    assert waited(wait=100, poll=2.0, clock=fake_time) == {'admission': 24.0}


def test_wait_by_admission_with_a_real_busy_section(holders):
    assert holders('admission').next() == ['held']
    began = time.monotonic()
    wait_by = waited(expect=orion_run.LockTimeout, wait=0.3, poll=0.1)
    assert list(wait_by) == ['admission'] and 0.3 <= wait_by['admission'] <= time.monotonic() - began


def test_wait_by_interrupted_inside_a_busy_admission(fake_time, monkeypatch):
    busy_admission(monkeypatch, fake_time, KeyboardInterrupt())
    assert waited(expect=KeyboardInterrupt, wait=100, clock=fake_time) == {'admission': 10.0}


def test_wait_by_an_unusable_lock_file_is_not_a_wait(fake_time, monkeypatch):
    busy_admission(monkeypatch, fake_time, run_locks.LockError('unusable'))
    assert waited(expect=orion_run.LockError, wait=100, clock=fake_time) == {}


def test_wait_by_follows_a_cause_that_changes_between_tries(fake_time):
    declare_recent(3.0)
    readings = iter([1.0, 7.0, 1.0, 1.0, 100.0])  # tries at 0, 5, 10, 15 and 20 s
    wait_by = {}
    with acquire(1, ram=3.0, margin=2.0, wait=100, poll=5.0, reader=lambda: next(readings), clock=fake_time,
                 wait_by=wait_by):
        fake_time.advance(50.0)  # the body is not a wait
    assert wait_by == {'ram': 15.0, 'ram_recent': 5.0}


def test_wait_by_leaves_out_only_the_time_inside_the_tries(fake_time):
    readings = iter([1.0, 1.0, 100.0])

    def slow_reader():
        fake_time.advance(0.25)
        return next(readings)

    wait_by = waited(ram=3.0, wait=100, poll=5.0, reader=slow_reader, clock=fake_time)
    assert wait_by == {'ram': 10.0} and fake_time.now - sum(wait_by.values()) == 3 * 0.25


def test_wait_by_is_empty_without_a_wait(fake_time):
    assert waited(ram=3.0, reader=lambda: 100.0, clock=fake_time) == {}


def test_wait_by_names_the_cause_of_a_single_failed_try(fake_time):
    assert waited(expect=orion_run.LockTimeout, ram=3.0, wait=0, reader=lambda: 1.0, clock=fake_time) == {'ram': 0.0}


def test_wait_by_interrupted_between_tries_keeps_the_wait_so_far(fake_time, monkeypatch):
    pauses = iter([5.0, 2.0])

    def sleep(_seconds):
        pause = next(pauses)
        fake_time.advance(pause)
        if pause == 2.0:
            raise KeyboardInterrupt

    monkeypatch.setattr(run_admission.time, 'sleep', sleep)
    assert waited(expect=KeyboardInterrupt, ram=3.0, wait=100, reader=lambda: 1.0, clock=fake_time) == {'ram': 7.0}
    assert legacy_free_for_exclusive() and all_slots_free() and not tickets_on_disk()


def test_wait_by_failure_never_reaches_the_run(fake_time):
    class Broken(dict):
        def __setitem__(self, key, value):
            raise RuntimeError('cannot record')

    readings = iter([1.0, 100.0])
    ran = []
    with acquire(1, ram=3.0, wait=100, reader=lambda: next(readings), clock=fake_time, wait_by=Broken()):
        ran.append(1)
    assert ran and not tickets_on_disk()


@pytest.mark.parametrize('blocked, expected', [(4.0, {'admission': 4.0}), (0.05, {'admission': 0.05}), (0.049, {})],
                         ids=['long', 'at the threshold', 'below it'])
def test_wait_by_counts_the_time_blocked_entering_a_try_that_gets_in(fake_time, monkeypatch, blocked, expected):
    real = run_locks.admission

    def slow_admission(directory, timeout):
        fake_time.advance(blocked)  # blocked until the section is free; then this try is admitted
        return real(directory, timeout=timeout)

    monkeypatch.setattr(run_locks, 'admission', slow_admission)
    assert waited(clock=fake_time) == expected, 'TIME BLOCKED IN ADMISSION LOST'
