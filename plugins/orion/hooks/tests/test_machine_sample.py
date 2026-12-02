"""machine_sample: pure difference logic, Linux and macOS parsers (text fixtures, run on any system), the orchestration
of `sample` with scripted readers, and a real reading of this machine checked against independent sources."""
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOOKS))
import machine_sample as ms  # noqa: E402
from machine_sample import Proc  # noqa: E402

IS_WINDOWS = os.name == 'nt'
GB = float(1 << 30)


# ---------------------------------------------------------------------------------------------- rate and percentages

def test_rate_divides_the_difference_by_the_elapsed_time():
    assert ms.rate(100, 700, 60) == 10.0


def test_an_unchanged_counter_is_zero_not_null():
    assert ms.rate(5, 5, 60) == 0.0
    assert ms.rate(5, 5, 60, 1 << 32) == 0.0


@pytest.mark.parametrize('previous, current, elapsed', [
    (None, 5, 60), (5, None, 60), (5, 9, 0), (5, 9, -1), (5, 9, None), (9, 5, 60)])
def test_rate_is_none_when_it_cannot_be_trusted(previous, current, elapsed):
    assert ms.rate(previous, current, elapsed) is None


def test_rate_reads_a_backwards_32_bit_counter_as_one_wrap():
    wrap = 1 << 32
    assert ms.rate(wrap - 100, 500, 60, wrap) == 10.0  # (500 + 2**32 - (2**32 - 100)) / 60


def test_rate_treats_a_huge_backwards_jump_of_a_wrapping_counter_as_a_reset():
    wrap = 1 << 32
    assert ms.rate(3 * wrap // 4, wrap // 4 - 1, 60, wrap) is not None  # wrapped by a quarter turn: plausible
    assert ms.rate(wrap // 4, 10, 60, wrap) is None                   # went back by a quarter: a reset, not a wrap


def test_busy_pct_from_two_idle_total_pairs():
    assert ms.busy_pct((100, 200), (150, 400)) == 75.0  # idle grew 50 of 200 ticks


@pytest.mark.parametrize('previous, current', [
    (None, (1, 2)), ((1, 2), None), ((10, 20), (10, 20)),   # no time passed
    ((10, 20), (5, 40)),                                    # idle went backwards
    ((10, 20), (60, 30)),                                   # idle grew more than the total
    ((10, 20), (11, 10))])                                  # total went backwards
def test_busy_pct_none_for_impossible_pairs(previous, current):
    assert ms.busy_pct(previous, current) is None


def test_disk_busy_pct_clamps_to_100_and_rejects_bad_pairs():
    assert ms.disk_busy_pct((0, 0), (25, 100)) == 25.0
    assert ms.disk_busy_pct((0, 0), (500, 100)) == 100.0   # overlapping requests can add up to more than the time
    assert ms.disk_busy_pct((50, 100), (40, 200)) is None  # busy went backwards
    assert ms.disk_busy_pct((50, 100), (60, 100)) is None  # no time passed


@pytest.mark.parametrize('raw, expected', [
    ('chrome.exe', 'chrome.exe'),
    (r'C:\Users\someone\AppData\Local\tool\agent.exe', 'agent.exe'),
    ('/usr/local/bin/worker', 'worker'),
    ('/Applications/Some App.app/Contents/MacOS/Some App', 'Some App'),
    ('bad\x00na\x1bme', 'badname'),
    ('', '?'), ('   ', '?'), ('/', '?'),
    ('x' * 200, 'x' * ms.NAME_MAX)])
def test_file_name_keeps_a_file_name_only(raw, expected):
    assert ms.file_name(raw) == expected


@pytest.mark.parametrize('comm', ['kworker/u16:3-events', 'kworker/0:1H', 'ksoftirqd/0', 'migration/3', 'jbd2/sda1-8',
                                  'irq/129-nvme0q1'])
def test_a_linux_kernel_thread_name_is_kept_whole(comm):
    assert ms.clean_name(comm) == comm
    line = '42 (%s) S 2 0 0 0 -1 0 0 0 0 0 10 5 0 0 20 0 1 0 5 0 0 0' % comm
    assert ms.clean_name(ms.parse_proc_stat_line(line)[0]) == comm


def test_kernel_threads_of_one_family_stay_separate_in_top_cpu():
    procs = {1: Proc(ms.clean_name('ksoftirqd/0'), 0.0, 0.0, 0.0), 2: Proc(ms.clean_name('migration/0'), 0.0, 0.0, 0.0),
             3: Proc(ms.clean_name('ksoftirqd/1'), 0.0, 0.0, 0.0)}
    got = ms.top_cpu(procs, {1: 0.5, 2: 0.4, 3: 0.3})
    assert [entry['name'] for entry in got] == ['ksoftirqd/0', 'migration/0', 'ksoftirqd/1']


def test_clean_name_still_limits_length_and_drops_control_characters():
    assert ms.clean_name('a/b\x00c' + 'x' * 100) == ('a/bc' + 'x' * 100)[:ms.NAME_MAX]


# ---------------------------------------------------------------------------------------------- per-process cores

def snap(now, **procs):
    """Snapshot with pid-keyed Procs: snap(100.0, p1=Proc(...)) uses the number after 'p' as the pid."""
    return {'now': now, 'procs': {int(key[1:]): value for key, value in procs.items()}}


def test_cores_are_cpu_seconds_over_elapsed_for_the_same_process():
    before = snap(100.0, p7=Proc('a', 10.0, 5.0, 0.1))
    after = snap(160.0, p7=Proc('a', 10.0, 35.0, 0.1))
    assert ms.process_cores(before, after, 60.0) == {7: 0.5}


def test_a_process_born_between_samples_counts_all_its_cpu_time():
    before = snap(100.0)
    after = snap(160.0, p9=Proc('new', 130.0, 12.0, 0.1))
    assert ms.process_cores(before, after, 60.0) == {9: 0.2}


def test_a_reused_pid_is_a_new_process_not_a_negative_difference():
    before = snap(100.0, p7=Proc('old', 10.0, 500.0, 0.1))
    after = snap(160.0, p7=Proc('other', 140.0, 6.0, 0.1))  # same pid, started after the previous sample
    assert ms.process_cores(before, after, 60.0) == {7: 0.1}


def test_a_reused_pid_that_started_before_the_previous_sample_has_no_baseline():
    before = snap(100.0, p7=Proc('old', 10.0, 500.0, 0.1))
    after = snap(160.0, p7=Proc('other', 50.0, 6.0, 0.1))  # cannot be explained: left out, not guessed
    assert ms.process_cores(before, after, 60.0) == {}


def test_a_process_not_readable_before_has_no_baseline():
    before = snap(100.0)
    after = snap(160.0, p5=Proc('protected', 20.0, 900.0, 0.1))  # started long before: unknown CPU in the window
    assert ms.process_cores(before, after, 60.0) == {}


def test_a_cpu_counter_that_goes_backwards_is_dropped():
    before = snap(100.0, p3=Proc('a', 10.0, 50.0, 0.1), p4=Proc('b', 10.0, 5.0, 0.1))
    after = snap(160.0, p3=Proc('a', 10.0, 40.0, 0.1), p4=Proc('b', 10.0, 11.0, 0.1))
    assert ms.process_cores(before, after, 60.0) == {4: 0.1}


def test_a_process_that_exited_is_simply_absent():
    before = snap(100.0, p3=Proc('a', 10.0, 50.0, 0.1))
    assert ms.process_cores(before, snap(160.0), 60.0) == {}


@pytest.mark.parametrize('elapsed', [0, -5, None])
def test_no_elapsed_time_gives_no_cores(elapsed):
    snapshot = snap(100.0, p3=Proc('a', 10.0, 50.0, 0.1))
    assert ms.process_cores(snapshot, snapshot, elapsed) is None


def test_no_previous_snapshot_gives_no_cores():
    assert ms.process_cores(None, snap(100.0), 60.0) is None
    assert ms.process_cores(snap(100.0), None, 60.0) is None


# ---------------------------------------------------------------------------------------------- top lists

def named(pairs):
    """{pid: Proc} from [(name, cpu_s, ram_gb)], pids 1..n."""
    return {i + 1: Proc(name, 0.0, cpu, ram) for i, (name, cpu, ram) in enumerate(pairs)}


def test_top_cpu_sums_cores_per_name_counts_instances_and_ranks():
    procs = named([('chrome', 0, 0), ('chrome', 0, 0), ('chrome', 0, 0), ('code', 0, 0), ('idle', 0, 0)])
    cores = {1: 0.5, 2: 0.25, 3: 0.0, 4: 0.6, 5: 0.0}
    assert ms.top_cpu(procs, cores) == [{'name': 'chrome', 'n': 3, 'cores': 0.75}, {'name': 'code', 'n': 1, 'cores': 0.6}]


def test_top_cpu_is_limited_to_six_names_and_drops_quiet_programs():
    procs = named([('p%d' % i, 0, 0) for i in range(10)])
    cores = {pid: pid / 10 for pid in procs}
    cores[1] = 0.001  # below the floor
    result = ms.top_cpu(procs, cores)
    assert [r['name'] for r in result] == ['p9', 'p8', 'p7', 'p6', 'p5', 'p4']
    assert ms.top_cpu(procs, {pid: 0.0 for pid in procs}) == []


def test_top_process_lists_the_three_busiest_with_pids_and_breaks_ties_by_pid():
    procs = named([('a', 0, 0), ('b', 0, 0), ('c', 0, 0), ('d', 0, 0)])
    cores = {1: 1.0, 2: 2.0, 3: 2.0, 4: 0.5}
    assert ms.top_process(procs, cores) == [
        {'name': 'b', 'pid': 2, 'cores': 2.0}, {'name': 'c', 'pid': 3, 'cores': 2.0}, {'name': 'a', 'pid': 1, 'cores': 1.0}]


def test_top_ram_sums_memory_per_name_and_limits_to_six():
    procs = named([('a', 0, 1.0), ('a', 0, 0.5), ('b', 0, 1.2)] + [('x%d' % i, 0, 0.01 * i) for i in range(1, 9)])
    result = ms.top_ram(procs)
    assert result[0] == {'name': 'a', 'n': 2, 'gb': 1.5}
    assert result[1] == {'name': 'b', 'n': 1, 'gb': 1.2}
    assert len(result) == 6


# ---------------------------------------------------------------------------------------------- Linux parsers

PROC_STAT = """cpu  1000 50 400 8000 300 10 20 5 0 0
cpu0 500 25 200 4000 150 5 10 2 0 0
intr 12345
"""


def test_parse_stat_cpu_counts_iowait_as_idle():
    assert ms.parse_stat_cpu(PROC_STAT) == (8300, 9785)  # idle 8000 + iowait 300; sum of the first 8 fields


@pytest.mark.parametrize('text', ['', 'cpu0 1 2 3 4 5\n', 'cpu  1 2\n', 'cpu  a b c d e\n'])
def test_parse_stat_cpu_rejects_garbage(text):
    with pytest.raises(ValueError):
        ms.parse_stat_cpu(text)


def test_parse_vmstat_reads_the_swap_counters_only():
    text = 'nr_free_pages 123\npswpin 40\npswpout 70\npgmajfault 9\n'
    assert ms.parse_vmstat(text) == {'pages_in': 40, 'pages_out': 70}
    assert ms.parse_vmstat('pswpin x\n') == {}


DISKSTATS = """   8       0 sda 100 0 2000 50 200 0 4000 80 3 900 130 0 0 0 0
   8       1 sda1 90 0 1800 40 190 0 3800 70 0 850 110 0 0 0 0
 259       0 nvme0n1 10 0 200 5 20 0 400 8 7 60 13 0 0 0 0
   7       0 loop0 1 0 2 0 0 0 0 0 0 0 0
"""


def test_parse_diskstats_keeps_whole_disks_with_busy_ms_and_in_flight():
    got = ms.parse_diskstats(DISKSTATS, {'sda', 'nvme0n1'}, 5000.0)
    assert got == {'sda': (900, 5000.0, 3), 'nvme0n1': (60, 5000.0, 7)}


def test_parse_proc_stat_line_takes_the_name_between_the_first_and_last_parenthesis():
    tail = ' '.join(['S', '1', '1', '1', '0', '-1', '4194304', '100', '0', '0', '0', '250', '150', '0', '0', '20', '0',
                    '1', '0', '123456', '1000000', '777', '18446744073709551615'])
    line = '4242 (we ird) name (x)) ' + tail
    assert ms.parse_proc_stat_line(line) == ('we ird) name (x)', 400, 123456, 777)


@pytest.mark.parametrize('text', ['', '1 (a', '1 (a) S 1 2', '1 a) S'])
def test_parse_proc_stat_line_rejects_truncated_lines(text):
    with pytest.raises((ValueError, IndexError)):
        ms.parse_proc_stat_line(text)


MEMINFO = """MemTotal:       16000000 kB
MemFree:         1000000 kB
MemAvailable:    8000000 kB
SwapTotal:       2000000 kB
SwapFree:        1500000 kB
CommitLimit:    10000000 kB
Committed_AS:    6000000 kB
"""


def test_linux_meminfo_maps_the_fields_and_computes_swap_used(monkeypatch):
    monkeypatch.setattr(ms, '_read_text', lambda path, limit=0: MEMINFO)
    got = ms.linux_meminfo()
    assert got['free_ram_gb'] == pytest.approx(8000000 * 1024 / GB)
    assert got['total_ram_gb'] == pytest.approx(16000000 * 1024 / GB)
    assert got['commit_gb'] == pytest.approx(6000000 * 1024 / GB)
    assert got['commit_limit_gb'] == pytest.approx(10000000 * 1024 / GB)
    assert got['swap_used_gb'] == pytest.approx(500000 * 1024 / GB)


def test_linux_meminfo_leaves_out_what_the_kernel_does_not_say(monkeypatch):
    monkeypatch.setattr(ms, '_read_text', lambda path, limit=0: 'MemTotal: 100 kB\n')
    assert ms.linux_meminfo() == {'total_ram_gb': pytest.approx(100 * 1024 / GB)}


# ---------------------------------------------------------------------------------------------- macOS parsers

@pytest.mark.parametrize('text, seconds', [
    ('0:00.50', 0.5), ('1:02.25', 62.25), ('1:02:03', 3723.0), ('2-01:00:00', 2 * 86400 + 3600), ('7.5', 7.5)])
def test_parse_cputime(text, seconds):
    assert ms.parse_cputime(text) == seconds


def test_parse_cputime_rejects_garbage():
    with pytest.raises(ValueError):
        ms.parse_cputime('abc')


PS_OUTPUT = """    1  9000     0:12.50 Tue Dec  1 08:00:00 2026 /sbin/launchd
  345 204800  1:02:03 Tue Dec  1 09:30:15 2026 /Applications/Some App.app/Contents/MacOS/Some App
  346 1024  0:00.01 Wed Dec  2 10:00:00 2026 /usr/bin/odd (name)
 bad line
  347 x  0:00.01 Wed Dec  2 10:00:00 2026 /usr/bin/broken
"""


def test_parse_ps_gives_names_only_and_skips_bad_lines():
    procs = ms.parse_ps(PS_OUTPUT)
    assert sorted(procs) == [1, 345, 346]
    assert procs[345].name == 'Some App'
    assert procs[345].cpu_s == 3723.0
    assert procs[345].ram_gb == pytest.approx(204800 * 1024 / GB)
    assert procs[346].name == 'odd (name)'
    assert procs[345].start > procs[1].start
    assert '/' not in ''.join(p.name for p in procs.values())


VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               1000.
Pages active:                             5000.
Pages inactive:                           2000.
Pages speculative:                         500.
Pageins:                                 70000.
Pageouts:                                  300.
"Translation faults":                    99999.
"""


def test_parse_vm_stat_uses_the_page_size_of_the_header():
    got = ms.parse_vm_stat(VM_STAT)
    assert got['free_ram_gb'] == pytest.approx(3500 * 16384 / GB)
    assert (got['pages_in'], got['pages_out']) == (70000, 300)


def test_parse_vm_stat_without_free_pages_leaves_the_field_out():
    assert 'free_ram_gb' not in ms.parse_vm_stat('Pageins: 5.\n')


@pytest.mark.parametrize('text, gb', [
    ('total = 2048.00M  used = 1024.00M  free = 1024.00M  (encrypted)', 1.0),
    ('total = 4.00G  used = 0.50G  free = 3.50G', 0.5),
    ('total = 0.00M  used = 0.00M  free = 0.00M', 0.0)])
def test_parse_swapusage(text, gb):
    assert ms.parse_swapusage(text) == pytest.approx(gb)


def test_parse_swapusage_rejects_garbage():
    with pytest.raises((ValueError, IndexError, KeyError)):
        ms.parse_swapusage('nothing useful')


# ---------------------------------------------------------------------------------------------- sample() with scripted readers

class Script:
    """A reader that returns the next scripted value, or raises it when it is an exception."""

    def __init__(self, *values):
        self.values = list(values)

    def __call__(self):
        value = self.values.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value


def memory_reader(name, *values):
    reader = Script(*values)
    reader.__name__ = name
    return reader


@pytest.fixture
def clock(monkeypatch):
    """Replace the module's `time` with a scripted monotonic clock (only the module's own name is replaced)."""
    state = {'now': 1000.0}
    monkeypatch.setattr(ms, 'time', types.SimpleNamespace(monotonic=lambda: state['now'], time=time.time))
    return state


def install(monkeypatch, **readers):
    backend = {'cpus': Script(4, 4), 'cpu': Script((100, 200), (150, 400)),
               'memory': (memory_reader('mem', {'free_ram_gb': 2.0, 'total_ram_gb': 8.0, 'pages_in': 1000, 'pages_out': 50},
                                        {'free_ram_gb': 1.5, 'total_ram_gb': 8.0, 'pages_in': 1600, 'pages_out': 110}),),
               'disks': Script({'d0': (0, 0, 1)}, {'d0': (30, 100, 2)}),
               'procs': Script(snap(1000.0 - 5, p1=Proc('a', 1.0, 10.0, 1.0), p2=Proc('b', 1.0, 20.0, 0.5)),
                               snap(1060.0, p1=Proc('a', 1.0, 40.0, 1.0), p2=Proc('b', 1.0, 20.1, 0.5),
                                    p3=Proc('c', 1030.0, 6.0, 0.2))),
               'wrap': None}
    backend.update(readers)
    monkeypatch.setattr(ms, '_backend', lambda: backend)
    monkeypatch.setattr(ms.sys, 'platform', ms.sys.platform)  # platform tag stays what the module compares with


def test_first_sample_has_every_key_and_null_rates(monkeypatch, clock):
    install(monkeypatch)
    row, state = ms.sample(None)
    assert tuple(row) == ms.ROW_KEYS
    assert row['gap_s'] is None and row['cpu_pct'] is None
    assert row['pages_in_s'] is None and row['pages_out_s'] is None
    assert row['top_cpu'] is None and row['top_process'] is None
    assert row['disks'] == [{'disk': 'd0', 'busy_pct': None, 'queue': 1}]
    assert row['cpus'] == 4 and row['free_ram_gb'] == 2.0 and row['processes'] == 2
    assert row['top_ram'][0] == {'name': 'a', 'n': 1, 'gb': 1.0}
    assert row['errors'] == []
    json.dumps(row)
    assert state is not None


def test_second_sample_computes_the_rates_from_the_differences(monkeypatch, clock):
    install(monkeypatch)
    _, state = ms.sample(None)
    clock['now'] += 60.0
    row, _ = ms.sample(state)
    assert row['gap_s'] == 60.0
    assert row['cpu_pct'] == 75.0                       # idle +50 of +200 ticks
    assert row['pages_in_s'] == 10.0                    # +600 pages / 60 s
    assert row['pages_out_s'] == 1.0
    assert row['disks'] == [{'disk': 'd0', 'busy_pct': 30.0, 'queue': 2}]
    cpu = {entry['name']: entry for entry in row['top_cpu']}
    assert cpu['a']['cores'] == 0.5                     # 30 s over 60 s
    assert cpu['c']['cores'] == 0.1                     # born inside the window: 6 s over 60 s
    assert 'b' not in cpu                               # 0.1 s over 60 s is below the floor
    assert [p['pid'] for p in row['top_process']] == [1, 3]
    assert row['errors'] == []


def test_a_failed_reading_is_null_with_a_short_error_and_the_others_stay(monkeypatch, clock):
    leaky = OSError(r'cannot open C:\Users\secret\file.db')
    install(monkeypatch, cpu=Script(leaky), disks=Script(PermissionError('/home/secret/disk')))
    row, state = ms.sample(None)
    assert row['cpu_pct'] is None and row['disks'] is None
    assert sorted(row['errors']) == ['cpu:OSError', 'disks:PermissionError']
    assert row['free_ram_gb'] == 2.0 and row['processes'] == 2 and row['cpus'] == 4
    assert 'secret' not in json.dumps(row)
    assert state is not None


def test_a_failed_memory_reader_keeps_the_other_memory_readers(monkeypatch, clock):
    good = memory_reader('good', {'total_ram_gb': 8.0})
    bad = memory_reader('bad', ValueError('x'))
    install(monkeypatch, memory=(bad, good))
    row, _ = ms.sample(None)
    assert row['total_ram_gb'] == 8.0 and row['free_ram_gb'] is None
    assert row['errors'] == ['bad:ValueError']


def test_a_failed_process_reading_nulls_only_the_process_fields(monkeypatch, clock):
    install(monkeypatch, procs=Script(OSError('boom')))
    row, _ = ms.sample(None)
    assert row['processes'] is None and row['top_ram'] is None and row['top_cpu'] is None
    assert row['errors'] == ['procs:OSError'] and row['cpus'] == 4


def test_a_reading_that_fails_once_leaves_no_wrong_number_in_the_next_sample(monkeypatch, clock):
    install(monkeypatch, cpus=lambda: 4, cpu=Script((100, 200), OSError('x'), (150, 400)), memory=(), disks=None,
            procs=lambda: snap(1000.0))
    _, state = ms.sample(None)
    clock['now'] += 60.0
    row2, state2 = ms.sample(state)
    assert row2['cpu_pct'] is None and row2['errors'] == ['cpu:OSError']
    clock['now'] += 60.0
    row3, _ = ms.sample(state2)
    assert row3['cpu_pct'] is None  # no baseline after a failure: null, never a number across the hole
    assert row3['errors'] == []


def test_zero_elapsed_time_gives_null_rates_not_a_division_error(monkeypatch, clock):
    install(monkeypatch)
    _, state = ms.sample(None)
    row, _ = ms.sample(state)  # the clock did not move
    assert row['gap_s'] is None and row['pages_in_s'] is None and row['top_cpu'] is None
    assert row['errors'] == []


def test_a_clock_that_goes_backwards_gives_null_rates(monkeypatch, clock):
    install(monkeypatch)
    _, state = ms.sample(None)
    clock['now'] -= 30.0
    row, _ = ms.sample(state)
    assert row['gap_s'] is None and row['pages_in_s'] is None


def test_a_counter_that_goes_backwards_is_null(monkeypatch, clock):
    mem = (memory_reader('mem', {'pages_in': 900}, {'pages_in': 100}),)
    install(monkeypatch, memory=mem)
    _, state = ms.sample(None)
    clock['now'] += 60.0
    assert ms.sample(state)[0]['pages_in_s'] is None


def test_page_counters_that_wrap_are_read_through_the_backend_wrap(monkeypatch, clock):
    wrap = 1 << 32
    mem = (memory_reader('mem', {'pages_in': wrap - 60}, {'pages_in': 540}),)
    install(monkeypatch, memory=mem, wrap=wrap)
    _, state = ms.sample(None)
    clock['now'] += 60.0
    assert ms.sample(state)[0]['pages_in_s'] == 10.0


def test_above_64_cpus_the_percentage_comes_from_the_programs_not_one_group(monkeypatch, clock):
    install(monkeypatch, cpus=Script(128, 128))
    _, state = ms.sample(None)
    clock['now'] += 60.0
    row, _ = ms.sample(state)
    assert row['cpus'] == 128
    assert row['cpu_pct'] == pytest.approx(100.0 * (0.5 + 0.1 + 0.1 / 60) / 128, abs=0.1)  # a, c and b


def test_without_a_whole_machine_counter_the_percentage_is_derived_from_the_programs(monkeypatch, clock):
    install(monkeypatch, cpu=None, cpus=Script(2, 2))
    _, state = ms.sample(None)
    clock['now'] += 60.0
    row, _ = ms.sample(state)
    assert row['cpu_pct'] == pytest.approx(100.0 * (0.5 + 0.1 + 0.1 / 60) / 2, abs=0.1)
    assert row['errors'] == []


def test_a_state_from_another_system_or_garbage_is_ignored(monkeypatch, clock):
    install(monkeypatch)
    for bad in ({'platform': 'other', 'mono': 1.0}, 'text', 42, {}, {'platform': sys.platform, 'mono': 'x'}):
        install(monkeypatch)
        row, state = ms.sample(bad)
        assert tuple(row) == ms.ROW_KEYS and state is not None
        assert row['cpu_pct'] is None


def test_unsupported_system_gives_a_row_of_nulls_and_no_state(monkeypatch):
    monkeypatch.setattr(ms, '_backend', lambda: None)
    row, state = ms.sample(None)
    assert tuple(row) == ms.ROW_KEYS and state is None
    assert row['errors'] == ['platform:unsupported']


def test_sample_never_raises_an_exception_even_when_the_machinery_breaks(monkeypatch):
    def explode():
        raise RuntimeError(r'C:\private\path')

    monkeypatch.setattr(ms, '_backend', explode)
    row, state = ms.sample(None)
    assert tuple(row) == ms.ROW_KEYS and state is None
    assert row['errors'] == ['sample:RuntimeError'] and 'private' not in json.dumps(row)


def test_a_reader_that_returns_garbage_falls_back_to_a_row_of_nulls(monkeypatch, clock):
    install(monkeypatch, procs=Script({'now': 1.0, 'procs': 'not a dict'}))
    row, state = ms.sample(None)
    assert tuple(row) == ms.ROW_KEYS and state is None and len(row['errors']) == 1


def test_privacy_only_the_file_name_of_a_program_reaches_the_row(monkeypatch, clock):
    name = ms.file_name(r'C:\Users\someone\secret-project\tool.exe')
    install(monkeypatch, procs=Script(snap(1000.0, p1=Proc(name, 1.0, 5.0, 1.0)),
                                      snap(1060.0, p1=Proc(name, 1.0, 35.0, 1.0))))
    _, state = ms.sample(None)
    clock['now'] += 60.0
    row, _ = ms.sample(state)
    text = json.dumps(row)
    assert 'tool.exe' in text
    assert 'someone' not in text and 'secret-project' not in text and 'C:' not in text


# ---------------------------------------------------------------------------------------------- the real machine

KEYS = set(ms.ROW_KEYS)


def real_pair(pause=2.0):
    """Two real samples `pause` seconds apart: (row, state, row, state)."""
    row1, state1 = ms.sample(None)
    time.sleep(pause)
    row2, state2 = ms.sample(state1)
    return row1, state1, row2, state2


@pytest.mark.parametrize('platform, expected', [
    ('linux', ['linux_cpus', 'linux_cpu', 'linux_meminfo', 'linux_vmstat', 'linux_disks', 'linux_procs']),
    ('darwin', ['mac_cpus', None, 'mac_vm', 'mac_sysctl', None, 'mac_procs'])])
def test_the_backend_follows_the_platform(monkeypatch, platform, expected):
    monkeypatch.setattr(ms.os, 'name', 'posix')
    monkeypatch.setattr(ms.sys, 'platform', platform)
    backend = ms._backend()
    names = [getattr(backend[key], '__name__', None) if key != 'memory' else None for key in ('cpus', 'cpu')]
    memory = [reader.__name__ for reader in backend['memory']]
    got = [names[0], names[1]] + memory + [getattr(backend['disks'], '__name__', None),
                                           getattr(backend['procs'], '__name__', None)]
    assert got == expected


def test_an_unknown_platform_has_no_backend(monkeypatch):
    monkeypatch.setattr(ms.os, 'name', 'posix')
    monkeypatch.setattr(ms.sys, 'platform', 'plan9')
    assert ms._backend() is None


def test_a_real_sample_on_any_system_is_complete_and_json_ready():
    row, state = ms.sample(None)
    assert set(row) == KEYS and state is not None
    json.dumps(row)
    row2, _ = ms.sample(state)
    assert set(row2) == KEYS
    assert row2['gap_s'] is not None and row2['gap_s'] > 0


@pytest.mark.skipif(not IS_WINDOWS, reason='real Windows readers')
class TestRealWindows:
    def test_every_reading_works_and_nothing_failed(self):
        _, _, row, _ = real_pair(1.0)
        assert row['errors'] == []
        assert row['cpus'] == (os.cpu_count() or 0) or row['cpus'] > 0
        assert 0.0 <= row['cpu_pct'] <= 100.0
        assert row['pages_in_s'] >= 0 and row['pages_out_s'] >= 0
        assert row['commit_gb'] > 0 and row['commit_limit_gb'] >= row['commit_gb'] - 0.5
        assert row['swap_used_gb'] >= 0
        assert row['disks'] and all(d['queue'] >= 0 for d in row['disks'])
        assert row['processes'] > 20 and len(row['top_ram']) == 6 and len(row['top_process']) <= 3

    def test_free_and_total_ram_agree_with_an_independent_source(self):
        script = ('$o = Get-CimInstance Win32_OperatingSystem; '
                  '"$($o.FreePhysicalMemory) $($o.TotalVisibleMemorySize)"')
        try:
            before = ms.sample(None)[0]
            out = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
                                 capture_output=True, text=True, timeout=60, check=True).stdout.split()
            after = ms.sample(None)[0]
        except (OSError, subprocess.SubprocessError):
            pytest.skip('independent source (PowerShell CIM) not available')
        free_kb, total_kb = int(out[0]), int(out[1])
        independent_free = free_kb / (1 << 20)
        assert min(before['free_ram_gb'], after['free_ram_gb']) - 1.0 <= independent_free <= \
            max(before['free_ram_gb'], after['free_ram_gb']) + 1.0
        assert abs(after['total_ram_gb'] - total_kb / (1 << 20)) < 0.6  # visible memory excludes hardware-reserved RAM

    def test_a_child_burning_one_core_shows_about_one_core_under_its_name(self):
        burner = ('import os, sys, time\n'
                  'print(os.getpid(), flush=True)\n'
                  'end = time.time() + 4.0\n'
                  'while time.time() < end:\n'
                  '    pass\n')
        child = subprocess.Popen([getattr(sys, '_base_executable', sys.executable), '-c', burner],
                                 stdout=subprocess.PIPE, text=True)
        try:
            pid = int(child.stdout.readline())
            _, state1 = ms.sample(None)
            time.sleep(2.0)
            row, state2 = ms.sample(state1)
            cores = ms.process_cores(state1['snapshot'], state2['snapshot'], row['gap_s'])
        finally:
            child.kill()
            child.wait()
        assert 0.8 <= cores[pid] <= 1.2
        assert state2['snapshot']['procs'][pid].name.lower().startswith('python')
        assert any(entry['pid'] == pid for entry in row['top_process']) or len(row['top_process']) == 3

    def test_system_cpu_percentage_matches_the_sum_of_process_cores(self):
        _, state1, row, state2 = real_pair(3.0)
        cores = ms.process_cores(state1['snapshot'], state2['snapshot'], row['gap_s'])
        from_processes = 100.0 * sum(cores.values()) / row['cpus']
        # interrupts and DPCs belong to no process, so system >= processes; no upper bound: programs born and gone inside
        # the window, or started before the first sample, are not in the process sum and can be a large share under load
        assert row['cpu_pct'] >= from_processes - 5.0

    def test_total_cpu_time_is_cpus_times_elapsed_whatever_the_load(self):
        _, state1, row, state2 = real_pair(3.0)
        total_s = (state2['cpu'][1] - state1['cpu'][1]) / 1e7  # busy + idle, 100 ns ticks
        assert total_s == pytest.approx(row['cpus'] * row['gap_s'], rel=0.10)

    def test_top_ram_counts_private_bytes_not_the_working_set(self):
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS_EX
            _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD), ('PeakWorkingSetSize', ctypes.c_size_t),
                        ('WorkingSetSize', ctypes.c_size_t), ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
                        ('QuotaPagedPoolUsage', ctypes.c_size_t), ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
                        ('QuotaNonPagedPoolUsage', ctypes.c_size_t), ('PagefileUsage', ctypes.c_size_t),
                        ('PeakPagefileUsage', ctypes.c_size_t), ('PrivateUsage', ctypes.c_size_t)]

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.K32EmptyWorkingSet.argtypes = [ctypes.c_void_p]
        kernel32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(Counters), wintypes.DWORD]
        holder = ('import os, sys\nblock = bytearray(400 << 20)\nfor i in range(0, len(block), 4096):\n    block[i] = 1\n'
                  'print(os.getpid(), flush=True)\nsys.stdin.readline()\n')
        child = subprocess.Popen([getattr(sys, '_base_executable', sys.executable), '-c', holder],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            pid = int(child.stdout.readline())
            handle = kernel32.OpenProcess(0x0400 | 0x0100, False, pid)  # QUERY_INFORMATION | SET_QUOTA
            assert handle
            try:
                assert kernel32.K32EmptyWorkingSet(handle)  # the memory is still committed, no longer resident
                counters = Counters()
                counters.cb = ctypes.sizeof(counters)
                assert kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
            finally:
                kernel32.CloseHandle(handle)
            seen = ms.sample(None)[1]['snapshot']['procs'][pid]
        finally:
            child.kill()
            child.wait()
        assert counters.PrivateUsage > 300 << 20
        assert counters.WorkingSetSize < counters.PrivateUsage / 2  # the working set would hide this program
        assert seen.ram_gb * GB == pytest.approx(counters.PrivateUsage, rel=0.05)

    def test_a_protected_process_is_still_listed(self):
        procs = ms.sample(None)[1]['snapshot']['procs']
        assert any(p.name == 'System' for p in procs.values())  # not openable with OpenProcess; read without a handle

    def test_the_real_row_holds_names_only(self):
        _, _, row, _ = real_pair(1.0)
        text = json.dumps(row)
        for forbidden in ('\\', ':\\', os.environ.get('USERNAME', '\0'), os.environ.get('COMPUTERNAME', '\0')):
            assert forbidden not in text

    def test_handles_do_not_grow_and_the_cost_is_small_over_200_samples(self):
        import ctypes
        kernel32 = ctypes.WinDLL('kernel32')
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.GetProcessHandleCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]

        def handles():
            count = ctypes.c_ulong(0)
            assert kernel32.GetProcessHandleCount(kernel32.GetCurrentProcess(), ctypes.byref(count))
            return count.value

        state = None
        for _ in range(5):  # warm up: libraries and the first buffers
            row, state = ms.sample(state)
        before, cpu0, wall0 = handles(), time.process_time(), time.perf_counter()
        for _ in range(200):
            row, state = ms.sample(state)
        cpu_per_sample = (time.process_time() - cpu0) / 200
        wall_per_sample = (time.perf_counter() - wall0) / 200
        print('handles %d -> %d, cpu %.1f ms/sample, wall %.1f ms/sample' % (before, handles(), cpu_per_sample * 1000,
                                                                             wall_per_sample * 1000))
        assert row['errors'] == []
        assert handles() <= before
        assert cpu_per_sample < 0.15 and wall_per_sample < 0.5  # loose bounds: measured about 9 ms on the dev machine
