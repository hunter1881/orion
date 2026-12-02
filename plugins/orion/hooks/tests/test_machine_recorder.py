"""The opt-in machine recorder (hooks/machine_recorder.py): the SessionStart hook, the loop, its end, its files.

Two kinds of tests: the loop in this process with a fake clock, sampler and session list; and the real hook through
run-hook.cmd from a COPY of the plugin whose interval and grace are shortened and whose sampler is a fake. No test uses the
real home (conftest.py sets ORION_RUN_HOME), and the `plugin` fixture fails if a recorder process outlives its test.
"""
import ast
import contextlib
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOOKS))

import background_check as bc  # noqa: E402
import machine_recorder as mr  # noqa: E402
import run_locks  # noqa: E402

WIN = os.name == 'nt'
TODAY = datetime.date(2030, 6, 15)
INTERVAL, GRACE, CONFIRM = 60.0, 1800.0, 2.0


def write_settings(home, text):
    path = Path(home) / '.claude' / 'orion.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def turn_on(home):
    return write_settings(home, '{"machine_recorder": true}')


@pytest.fixture
def home(isolated_run_home):
    return isolated_run_home


@pytest.fixture
def folder(home):
    path = home / mr.FOLDER
    path.mkdir(parents=True)
    return path


def link_folder(link, target):
    if WIN:
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)], check=True, capture_output=True)
    else:
        os.symlink(target, link, target_is_directory=True)


# ---------------------------------------------------------------------------------------------- AC1: the setting

@pytest.mark.parametrize('text,expected', [
    ('{"machine_recorder": true}', True),
    ('{"machine_recorder": false}', False),
    ('{"machine_recorder": 1}', False),
    ('{"machine_recorder": "true"}', False),
    ('{"machine_recorder": [true]}', False),
    ('{"machine_recorder": null}', False),
    ('{"Machine_Recorder": true}', False),
    ('{}', False), ('', False), ('[true]', False), ('true', False),
    ('{"machine_recorder": true', False),  # half written
    ('[' * 200000, False),  # too deep for the parser
])
def test_only_the_literal_true_turns_it_on(home, text, expected):
    write_settings(home, text)
    assert mr.enabled(home) is expected


def test_a_missing_or_unreadable_settings_file_is_off(home):
    assert mr.enabled(home) is False
    (home / '.claude' / 'orion.json').mkdir(parents=True)
    assert mr.enabled(home) is False


# ---------------------------------------------------------------------------------------------- sessions

def test_a_process_is_identified_by_pid_and_start_time():
    start = mr.process_start(os.getpid())
    assert start and start == mr.process_start(os.getpid())
    assert mr.is_running(mr.Session(os.getpid(), start))
    assert not mr.is_running(mr.Session(os.getpid(), start + '0')), 'a reused pid is another process'


def test_an_ended_process_is_gone_even_while_its_parent_still_holds_it():
    child = subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    session = mr.Session(child.pid, mr.process_start(child.pid))
    assert session.start and mr.is_running(session)
    child.stdin.close()
    child.stdout.read()  # the end of its output: it is ending, and nobody has collected it
    deadline = time.monotonic() + 20
    while mr.is_running(session) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not mr.is_running(session)
    child.wait()
    child.stdout.close()


def test_the_session_is_the_process_in_claude_pid(monkeypatch):
    monkeypatch.setenv('CLAUDE_PID', str(os.getpid()))
    assert mr.find_session() == mr.Session(os.getpid(), mr.process_start(os.getpid()))


@pytest.mark.parametrize('value', ['', '0', '-1', 'abc', '999999999', '9' * 40, '1 2', '١'])
def test_without_a_usable_claude_pid_the_nearest_claude_ancestor_is_used(monkeypatch, value):
    monkeypatch.setenv('CLAUDE_PID', value)
    me = os.getpid()
    monkeypatch.setattr(bc, 'list_processes', lambda: [bc.Proc(me, 70, 'python', 1.0, ''), bc.Proc(70, 80, 'sh', 2.0, ''),
                                                       bc.Proc(80, 1, 'claude', 3.0, '')])
    monkeypatch.setattr(mr, 'process_start', lambda pid: 'T80' if pid == 80 else None)
    assert mr.find_session() == mr.Session(80, 'T80')


def test_a_program_that_is_not_claude_is_never_taken_for_the_session(monkeypatch):
    monkeypatch.delenv('CLAUDE_PID', raising=False)
    me = os.getpid()
    monkeypatch.setattr(bc, 'list_processes', lambda: [bc.Proc(me, 70, 'python', 1.0, ''), bc.Proc(70, 80, 'node', 2.0, ''),
                                                       bc.Proc(80, 0, 'explorer', 3.0, '')])
    assert mr.find_session() is None


def test_linux_start_time_is_read_after_a_program_name_with_spaces_and_parentheses(monkeypatch):
    stat_line = '7 (a) b (x) S 1 ' + ' '.join(str(n) for n in range(5, 30))
    files = {'stat': stat_line, 'boot_id': 'BOOT\n'}
    monkeypatch.setattr(Path, 'read_text', lambda self, **kw: files[self.name])
    assert mr._linux_start(7) == 'BOOT:22'  # proc(5): starttime is field 22
    files['stat'] = stat_line.replace(' S ', ' Z ')
    assert mr._linux_start(7) is None


def test_ps_start_time_is_read_with_a_fixed_zone_and_ignores_zombies(monkeypatch):
    seen = {}

    def fake_run(args, **kw):
        seen.update(kw, args=args)
        return subprocess.CompletedProcess(args, 0, stdout=seen['out'])

    monkeypatch.setattr(mr.subprocess, 'run', fake_run)
    seen['out'] = 'Ss   Mon Jun 10 09:00:00 2030    \n'
    assert mr._ps_start(7) == 'Mon Jun 10 09:00:00 2030'
    assert seen['env']['TZ'] == 'UTC0' and seen['env']['LC_ALL'] == 'C' and seen['timeout'] and seen['args'][-1] == '7'
    seen['out'] = 'Z    Mon Jun 10 09:00:00 2030\n'
    assert mr._ps_start(7) is None
    seen['out'] = ''
    assert mr._ps_start(7) is None


def test_the_shipped_timings_and_retention():
    assert (mr.INTERVAL_S, mr.GRACE_S, mr.CONFIRM_S, mr.KEEP_DAYS) == (60.0, 1800.0, 2.0, 14)


# ---------------------------------------------------------------------------------------------- the registry

def test_register_adds_once_drops_the_ended_and_changes_the_mark(folder, monkeypatch):
    running = {1: 'a', 2: 'b'}
    monkeypatch.setattr(mr, 'process_start', running.get)
    mr.register(folder, mr.Session(1, 'a'))
    mr.register(folder, mr.Session(2, 'b'))
    sessions, mark = mr.read_registry(folder)
    assert sessions == [(1, 'a'), (2, 'b')]
    mr.register(folder, mr.Session(1, 'a'))
    assert sorted(mr.read_registry(folder)[0]) == [(1, 'a'), (2, 'b')] and mr.read_registry(folder)[1] != mark
    del running[2]
    mr.register(folder, None)
    assert mr.read_registry(folder)[0] == [(1, 'a')], 'the shorter text leaves nothing of the longer one behind'


@pytest.mark.parametrize('text', ['', 'x', '[]', '{"sessions": 5}', '{"sessions": [5, null, {}, {"pid": "1", "start": "a"}]}',
                                  '{"sessions": [{"pid": true, "start": "a"}, {"pid": -4, "start": "a"}, {"pid": 4}]}'])
def test_garbage_in_the_registry_is_ignored_and_replaced(folder, text, monkeypatch):
    (folder / mr.SESSIONS_FILE).write_text(text, encoding='utf-8')
    assert mr.read_registry(folder)[0] == []
    monkeypatch.setattr(mr, 'process_start', {1: 'a'}.get)
    mr.register(folder, mr.Session(1, 'a'))
    assert mr.read_registry(folder)[0] == [(1, 'a')]


def test_a_registry_nested_too_deep_is_empty_and_is_replaced(folder, monkeypatch):
    (folder / mr.SESSIONS_FILE).write_text('{"sessions": ' + '[' * 100000 + ']' * 100000 + '}', encoding='utf-8')
    assert mr.read_registry(folder) == ([], None)
    monkeypatch.setattr(mr, 'process_start', {1: 'a'}.get)
    mr.register(folder, mr.Session(1, 'a'))
    assert mr.read_registry(folder)[0] == [(1, 'a')]


# ---------------------------------------------------------------------------------------------- the loop (fake clock)

class World:
    """A recorder in this process: time passes only when it sleeps; `at` holds actions by moment; `alive` the sessions."""

    def __init__(self, home, monkeypatch):
        self.home, self.now, self.at, self.samples, self.alive = home, 0.0, {}, [], {}
        monkeypatch.setattr(mr, 'process_start', lambda pid: self.alive.get(pid))
        self.recorder = mr.Recorder(home, self.sampler, INTERVAL, GRACE, CONFIRM, clock=lambda: self.now, sleep=self.sleep)

    def sampler(self, state):
        self.samples.append(self.now)
        return {'ts': str(self.now), 'n': len(self.samples)}, state

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds
        for moment in sorted(m for m in self.at if m <= self.now):
            self.at.pop(moment)()
        assert self.now < 100 * GRACE, 'the recorder never ends'

    def register(self, pid):
        self.alive[pid] = 'start'
        mr.register(self.home / mr.FOLDER, mr.Session(pid, 'start'))


@pytest.fixture
def world(home, folder, monkeypatch):
    turn_on(home)
    return World(home, monkeypatch)


def assert_lock_free(folder):
    with run_locks.admission(folder):
        fd = mr.take_lock(folder)
        assert fd is not None, 'the recorder ended but still holds its lock'
        mr.release_lock(fd)


def test_one_line_per_interval_until_the_setting_is_turned_off(world, folder):
    world.register(1)
    world.at[10 * INTERVAL - 1] = lambda: write_settings(world.home, '{"machine_recorder": false}')
    assert world.recorder.run() is True
    assert world.samples == [n * INTERVAL for n in range(10)]
    assert world.now <= 10 * INTERVAL + CONFIRM, 'it ends within about one interval'
    rows = [json.loads(line) for f in folder.glob('machine-*.jsonl') for line in f.read_text().splitlines()]
    assert [r['n'] for r in rows] == list(range(1, 11))
    assert_lock_free(folder)


@pytest.mark.parametrize('change', [lambda f: f.unlink(), lambda f: f.write_text('{}'), lambda f: f.write_text('{"machine')])
def test_a_removed_or_malformed_settings_file_ends_it(world, change):
    world.register(1)
    world.at[INTERVAL / 2] = lambda: change(world.home / '.claude' / 'orion.json')
    world.recorder.run()
    assert world.samples == [0.0] and world.now <= INTERVAL + CONFIRM


def test_a_settings_file_that_is_unreadable_for_a_moment_does_not_end_it(world):
    world.register(1)
    world.at[INTERVAL - 1] = lambda: write_settings(world.home, '{"machine')
    world.at[INTERVAL + CONFIRM / 2] = lambda: turn_on(world.home)
    world.at[5 * INTERVAL] = lambda: write_settings(world.home, '{}')
    world.recorder.run()
    assert len(world.samples) >= 4


def test_it_ends_one_grace_after_the_last_session_process_is_gone(world, folder):
    world.register(1)
    world.register(2)
    world.at[600] = lambda: world.alive.pop(1)
    world.at[1199] = lambda: world.alive.pop(2)  # a crash: no event, the process is just not there any more
    world.recorder.run()
    assert 1140 + GRACE <= world.now <= 1200 + GRACE
    assert_lock_free(folder)


def test_a_reused_pid_does_not_keep_it_alive(world):
    world.register(1)
    world.at[600] = lambda: world.alive.update({1: 'another process'})
    world.recorder.run()
    assert world.now <= 660 + GRACE


def test_a_session_that_starts_during_the_grace_cancels_it(world):
    world.register(1)
    world.at[600] = lambda: world.alive.pop(1)
    world.at[600 + GRACE - 90] = lambda: world.register(2)
    world.at[4 * GRACE] = lambda: world.alive.pop(2)
    world.recorder.run()
    assert 5 * GRACE - INTERVAL <= world.now <= 5 * GRACE + INTERVAL


def test_a_start_without_a_known_session_only_renews_the_grace(world):
    world.at[1000] = lambda: mr.register(world.home / mr.FOLDER, None)
    world.recorder.run()
    assert 1000 + GRACE - INTERVAL <= world.now <= 1000 + GRACE + INTERVAL


def test_a_start_at_the_last_moment_is_seen_before_it_ends(world, monkeypatch):
    """The race of the module docstring: the hook registers while the recorder waits for the admission lock to end."""
    real, done = run_locks.admission, []

    @contextlib.contextmanager
    def admission(directory, **kw):
        if world.now >= GRACE and not done:
            done.append(world.now)
            world.register(5)
        with real(directory, **kw) as lock:
            yield lock

    monkeypatch.setattr(run_locks, 'admission', admission)
    world.at[3 * GRACE] = lambda: world.alive.pop(5)
    world.recorder.run()
    assert done and world.now >= 4 * GRACE - INTERVAL


def test_the_setting_turned_on_again_at_the_last_moment_is_seen_before_it_ends(world, monkeypatch):
    real, done = run_locks.admission, []
    world.register(1)
    world.at[INTERVAL - 1] = lambda: write_settings(world.home, '{}')

    @contextlib.contextmanager
    def admission(directory, **kw):
        if world.now > INTERVAL and not done:
            done.append(1)
            turn_on(world.home)
        with real(directory, **kw) as lock:
            yield lock

    monkeypatch.setattr(run_locks, 'admission', admission)
    world.at[5 * INTERVAL] = lambda: write_settings(world.home, '{}')
    world.recorder.run()
    assert done and len(world.samples) >= 4


def test_the_lock_is_released_while_the_admission_lock_is_held(world, monkeypatch):
    """Released later, a hook could still see a recorder that is already leaving."""
    held, real = [], mr.release_lock

    def release(fd):
        held.append(bool(run_locks._ADMISSIONS))
        real(fd)

    monkeypatch.setattr(mr, 'release_lock', release)
    world.recorder.run()
    assert held == [True]


def test_it_still_ends_when_the_admission_lock_cannot_be_used(world, folder, monkeypatch):
    real, calls = run_locks.admission, []

    def admission(directory, **kw):
        calls.append(1)
        if len(calls) > 1:
            raise run_locks.AdmissionTimeout('busy')
        return real(directory, **kw)

    monkeypatch.setattr(run_locks, 'admission', admission)
    world.recorder.run()
    assert GRACE <= world.now <= GRACE + INTERVAL
    monkeypatch.undo()
    assert_lock_free(folder)


def test_a_momentary_off_with_a_stuck_admission_lock_does_not_end_it(world, monkeypatch):
    """The second look at the setting happens before the admission lock, so a stuck lock cannot skip it."""
    real, calls = run_locks.admission, []

    def admission(directory, **kw):
        calls.append(1)
        if len(calls) > 1:
            raise run_locks.AdmissionTimeout('busy')
        return real(directory, **kw)

    monkeypatch.setattr(run_locks, 'admission', admission)
    world.at[INTERVAL - 1] = lambda: write_settings(world.home, '{"machine')
    world.at[INTERVAL + CONFIRM / 2] = lambda: turn_on(world.home)
    world.recorder.run()
    assert len(world.samples) >= 10 and world.now >= GRACE


def test_prune_runs_once_a_day_and_again_when_the_date_changes(world, folder, monkeypatch):
    class Day(datetime.date):
        current = TODAY

        @classmethod
        def today(cls):
            return cls.current

    monkeypatch.setattr(mr.datetime, 'date', Day)
    make_days(folder, *range(-16, 0))
    calls, real = [], mr.prune
    monkeypatch.setattr(mr, 'prune', lambda f, day: (calls.append(day), real(f, day))[1])

    def next_day():
        Day.current = TODAY + datetime.timedelta(days=1)

    world.at[5 * INTERVAL - 1] = next_day
    world.recorder.run()
    assert [str(d) for d in calls] == ['2030-06-15', '2030-06-16']
    assert len(list(folder.glob('machine-*.jsonl'))) == 14


def test_a_second_recorder_ends_at_once_and_leaves_the_first_alone(world, folder):
    with run_locks.admission(folder):
        fd = mr.take_lock(folder)
    try:
        assert world.recorder.run() is False
        assert world.samples == []
        with run_locks.admission(folder):
            assert mr.take_lock(folder) is None
    finally:
        mr.release_lock(fd)


@pytest.mark.skipif(WIN, reason='Windows refuses to delete the locked file')
def test_it_ends_when_its_folder_is_deleted(world, folder):
    world.register(1)
    world.at[INTERVAL / 2] = lambda: shutil.rmtree(folder)
    world.recorder.run()
    assert world.now <= INTERVAL and not folder.exists()


def test_failed_samples_and_failed_writes_lose_the_line_not_the_recorder(world, folder, monkeypatch):
    world.register(1)
    real_sampler, real_append = world.sampler, mr.append_row

    def sampler(state):
        row, state = real_sampler(state)
        if len(world.samples) == 2:
            raise RuntimeError('a reading')
        return row, state

    def append(where, row, day):
        if row['n'] == 3:
            raise OSError(28, 'No space left on device')
        real_append(where, row, day)

    world.recorder.sampler = sampler
    monkeypatch.setattr(mr, 'append_row', append)
    monkeypatch.setattr(mr, 'prune', lambda *a: 1 / 0)
    world.at[5 * INTERVAL - 1] = lambda: write_settings(world.home, '{}')
    world.recorder.run()
    rows = [json.loads(line) for f in folder.glob('machine-*.jsonl') for line in f.read_text().splitlines()]
    assert [r['n'] for r in rows] == [1, 4, 5]


def test_the_state_of_one_sample_is_given_to_the_next(world):
    given = []

    def sampler(state):
        given.append(state)
        return {'ts': 'x'}, len(given)

    world.recorder.sampler = sampler
    world.at[3 * INTERVAL - 1] = lambda: write_settings(world.home, '{}')
    world.recorder.run()
    assert given == [None, 1, 2]


def test_a_slow_sample_does_not_cause_a_burst(world):
    real = world.sampler

    def slow(state):
        if not world.samples:
            result = real(state)
            world.now += 10 * INTERVAL  # the machine froze
            return result
        return real(state)

    world.recorder.sampler = slow
    world.at[15 * INTERVAL] = lambda: write_settings(world.home, '{}')
    world.recorder.run()
    gaps = [b - a for a, b in zip(world.samples, world.samples[1:])]
    assert gaps[0] > 10 * INTERVAL and all(g == INTERVAL for g in gaps[1:]) and len(gaps) > 3


# ---------------------------------------------------------------------------------------------- files

def test_a_cut_line_is_not_glued_to_the_next_one(folder):
    daily = folder / 'machine-2030-06-15.jsonl'
    mr.append_row(folder, {'n': 1}, TODAY)
    with open(daily, 'ab') as f:
        f.write(b'{"n": 2, "cu')
    mr.append_row(folder, {'n': 3, 'name': 'café \ud800'}, TODAY)
    lines = daily.read_bytes().split(b'\n')
    assert json.loads(lines[0]) == {'n': 1} and json.loads(lines[2])['n'] == 3 and lines[3:] == [b'']


def test_nothing_is_written_through_a_hard_link(folder, tmp_path):
    victim = tmp_path / 'important.txt'
    victim.write_text('original')
    for name in ('machine-2030-06-15.jsonl', mr.SESSIONS_FILE, mr.LOCK_FILE):
        os.link(victim, folder / name)
    with pytest.raises(OSError):
        mr.append_row(folder, {'n': 1}, TODAY)
    with pytest.raises(OSError):
        mr.register(folder, None)
    with pytest.raises(OSError):
        mr.take_lock(folder)
    assert victim.read_text() == 'original'


def test_nothing_is_written_through_a_symbolic_link(folder, tmp_path):
    victim = tmp_path / 'important.txt'
    victim.write_text('original')
    try:
        os.symlink(victim, folder / 'machine-2030-06-15.jsonl')
        os.symlink(tmp_path / 'new.txt', folder / mr.SESSIONS_FILE)
    except OSError:
        pytest.skip('no right to create symbolic links')
    with pytest.raises(OSError):
        mr.append_row(folder, {'n': 1}, TODAY)
    with pytest.raises(OSError):
        mr.register(folder, None)
    assert victim.read_text() == 'original' and not (tmp_path / 'new.txt').exists()


def daily_name(day):
    return f'machine-{day.isoformat()}.jsonl'


def make_days(folder, *offsets):
    names = [daily_name(TODAY + datetime.timedelta(days=n)) for n in offsets]
    for name in names:
        (folder / name).write_text('{}\n')
    return names


def names(folder):
    return sorted(p.name for p in folder.iterdir())


def test_retention_keeps_the_14_newest_days(folder):
    kept = make_days(folder, *range(-13, 1))
    make_days(folder, -14, -15, -400)
    mr.prune(folder, TODAY)
    assert names(folder) == sorted(kept)


def test_retention_never_touches_anything_that_is_not_its_own_daily_file(folder):
    make_days(folder, *range(-13, 1))
    foreign = ['machine-2020-01-01.jsonl.bak', 'machine-2020-01-01.json', 'my-machine-2020-01-01.jsonl', 'machine-2020-02-30.jsonl',
               'machine-2020-1-1.jsonl', 'machine-20200101.jsonl', 'machine-2020-01-01.jsonl ~', 'notes.txt', mr.LOCK_FILE,
               mr.SESSIONS_FILE, 'machine-٢٠٢٠-01-01.jsonl', 'machine-0000-01-01.jsonl']
    for name in foreign:
        (folder / name).write_text('keep')
    (folder / 'machine-2019-01-01.jsonl').mkdir()
    (folder / 'machine-2019-01-01.jsonl' / 'inside.txt').write_text('keep')
    sub = folder / 'sub'
    sub.mkdir()
    (sub / 'machine-2018-01-01.jsonl').write_text('keep')
    before = names(folder)
    mr.prune(folder, TODAY)
    assert names(folder) == before and (sub / 'machine-2018-01-01.jsonl').exists()
    assert (folder / 'machine-2019-01-01.jsonl' / 'inside.txt').read_text() == 'keep'


def test_retention_leaves_links_and_their_targets_alone(folder, tmp_path):
    make_days(folder, *range(-13, 1))
    target = tmp_path / 'target'
    target.mkdir()
    (target / 'machine-2001-01-01.jsonl').write_text('keep')
    link_folder(folder / 'machine-2017-01-01.jsonl', target)
    with contextlib.suppress(OSError):  # needs a right on Windows
        os.symlink(target / 'machine-2001-01-01.jsonl', folder / 'machine-2016-01-01.jsonl')
    before = names(folder)
    mr.prune(folder, TODAY)
    assert names(folder) == before and (target / 'machine-2001-01-01.jsonl').read_text() == 'keep'


def test_a_linked_folder_is_refused_by_retention_recorder_and_hook(home, tmp_path, capsys, monkeypatch):
    target = tmp_path / 'elsewhere'
    target.mkdir()
    for n in range(20):
        (target / daily_name(TODAY - datetime.timedelta(days=n))).write_text('keep')
    (home / mr.FOLDER).parent.mkdir(parents=True)
    link_folder(home / mr.FOLDER, target)
    with pytest.raises(OSError):
        mr.prune(home / mr.FOLDER, TODAY)
    with pytest.raises(OSError):
        mr.Recorder(home, None).run()
    turn_on(home)
    monkeypatch.setattr(mr, 'launch', lambda folder: pytest.fail('started in a linked folder'))
    assert mr.hook() == 0
    assert 'link' in capsys.readouterr().out
    assert len(names(target)) == 20


def test_a_clock_that_jumps_ahead_does_not_wipe_the_history(folder):
    history = make_days(folder, *range(-13, 1))
    ahead = TODAY + datetime.timedelta(days=4000)
    (folder / daily_name(ahead)).write_text('{}\n')
    mr.prune(folder, ahead)
    assert len(set(history) - set(names(folder))) == 1, 'only the oldest day makes room for the new file'


def test_a_clock_that_jumps_back_does_not_wipe_the_history(folder):
    history = make_days(folder, *range(-13, 1))
    back = datetime.date(2001, 1, 1)
    (folder / daily_name(back)).write_text('{}\n')
    mr.prune(folder, back)
    assert set(history) < set(names(folder))


def test_files_dated_ahead_by_a_past_clock_error_do_not_push_out_real_days(folder):
    ahead = make_days(folder, *range(4000, 4020))
    real = make_days(folder, *range(-13, 1))
    mr.prune(folder, TODAY)
    assert set(names(folder)) == set(ahead + real)


def test_a_file_held_by_another_program_does_not_stop_the_retention(folder, monkeypatch):
    make_days(folder, *range(-16, 1))
    busy = daily_name(TODAY - datetime.timedelta(days=16))
    real = os.unlink

    def unlink(path, **kw):
        if str(path).endswith(busy):
            raise PermissionError(13, 'in use')
        real(path, **kw)

    monkeypatch.setattr(mr.os, 'unlink', unlink)
    mr.prune(folder, TODAY)
    assert len(names(folder)) == 15 and busy in names(folder)


def test_the_module_deletes_files_in_one_place_only():
    tree = ast.parse((HOOKS / 'machine_recorder.py').read_text(encoding='utf-8'))
    calls = [n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    assert [c for c in calls if c in ('unlink', 'remove', 'rmtree', 'rmdir', 'removedirs', 'rename')] == ['unlink']


# ---------------------------------------------------------------------------------------------- the hook, in this process

def test_the_hook_does_not_start_a_second_recorder_but_registers_its_session(home, folder, monkeypatch, capsys):
    turn_on(home)
    launched = []
    monkeypatch.setattr(mr, 'launch', launched.append)
    monkeypatch.setenv('CLAUDE_PID', str(os.getpid()))
    with run_locks.admission(folder):
        fd = mr.take_lock(folder)
    try:
        assert mr.hook() == 0
        assert launched == [] and [s.pid for s in mr.read_registry(folder)[0]] == [os.getpid()]
    finally:
        mr.release_lock(fd)
    assert mr.hook() == 0
    assert launched == [folder] and capsys.readouterr().out == ''


def test_a_failure_prints_one_ascii_line_with_the_fix_and_exits_zero(home, monkeypatch, capsys):
    turn_on(home)

    def refuse(folder):
        raise PermissionError(13, 'dénied →')

    monkeypatch.setattr(mr, 'launch', refuse)
    assert mr.hook() == 0
    out = capsys.readouterr().out
    assert out.count('\n') == 1 and out.isascii() and 'PermissionError' in out and 'Fix:' in out


def test_a_busy_admission_lock_does_not_hold_the_session(home, folder, monkeypatch, capsys):
    turn_on(home)
    monkeypatch.setattr(mr, 'HOOK_ADMISSION_S', 0.3)
    fd = run_locks.open_lock_file(folder / run_locks.ADMISSION_FILE)
    assert run_locks.try_exclusive(fd)
    began = time.monotonic()
    try:
        assert mr.hook() == 0
    finally:
        os.close(fd)
    out = capsys.readouterr().out
    assert time.monotonic() - began < 5 and 'busy' in out and 'next session start' in out and 'Nothing to do' in out
    assert 'orion-run' not in out and 'writable' not in out and 'not started' not in out


@pytest.mark.skipif(not WIN, reason='Job Objects are Windows only')
def test_a_job_that_refuses_breaking_away_falls_back_to_staying_in_it(folder, monkeypatch):
    tried = []

    def popen(command, creationflags, **options):
        tried.append(creationflags)
        if creationflags & subprocess.CREATE_BREAKAWAY_FROM_JOB:
            raise PermissionError(13, 'Access is denied', None, 5)

    monkeypatch.setattr(mr.subprocess, 'Popen', popen)
    mr.launch(folder)
    assert len(tried) == 2 and tried[0] == tried[1] | subprocess.CREATE_BREAKAWAY_FROM_JOB
    assert tried[1] & subprocess.DETACHED_PROCESS and tried[1] & subprocess.BELOW_NORMAL_PRIORITY_CLASS


def test_registered_for_every_session_start_source():
    """Resume, clear, compact and fork included: without a matcher a hook runs for all of them."""
    entries = json.loads((HOOKS / 'hooks.json').read_text(encoding='utf-8'))['hooks']['SessionStart']
    mine = [e for e in entries if any('machine_recorder.py' in h['command'] for h in e['hooks'])]
    assert len(mine) == 1 and 'matcher' not in mine[0] and len(mine[0]['hooks']) == 1
    assert mine[0]['hooks'][0]['timeout'] > mr.HOOK_ADMISSION_S


# ---------------------------------------------------------------------------------------------- the real hook and process

FAKE_SAMPLE = '''
import os, sys
def sample(state):
    row = {'ts': 'x', 'pid': os.getpid(), 'cwd': os.getcwd(), 'n': (state or 0) + 1}
    if os.name == 'nt':
        import ctypes
        k = ctypes.windll.kernel32
        row['window'], row['console'] = k.GetConsoleWindow(), k.GetConsoleProcessList((ctypes.c_uint * 1)(), 1)
        k.GetCurrentProcess.restype = ctypes.c_void_p
        k.GetPriorityClass.argtypes = [ctypes.c_void_p]
        row['priority'] = k.GetPriorityClass(k.GetCurrentProcess())
    else:
        row['priority'], row['sid'] = os.nice(0), os.getsid(0)
    return row, row['n']
'''
SHORT = {'INTERVAL_S': '0.2', 'GRACE_S': '3.0', 'CONFIRM_S': '0.1'}


class Plugin:
    def __init__(self, root, home, cache):
        self.hooks, self.home, self.folder, self.cache = root / 'hooks', home, home / mr.FOLDER, cache

    def start_hook(self, claude_pid=None, script='machine_recorder.py'):
        env = {**os.environ, 'PATH': str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'],
               'CLAUDE_PLUGIN_DATA': str(self.cache), 'CLAUDE_PID': str(claude_pid or '')}
        argv = ['cmd', '/c', '.\\run-hook.cmd', script] if WIN else ['sh', './run-hook.cmd', script]
        return subprocess.Popen(argv, cwd=self.hooks, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)

    def run_hook(self, claude_pid=None):
        """Seconds until the pipes are closed: a child that held one would make communicate() wait for it."""
        began = time.monotonic()
        hook = self.start_hook(claude_pid)
        out, err = hook.communicate(b'{"hook_event_name": "SessionStart"}', timeout=60)
        assert (hook.returncode, out, err) == (0, b'', b'')
        return time.monotonic() - began

    def rows(self):
        return [json.loads(line) for f in self.folder.glob('machine-*.jsonl') for line in f.read_text().splitlines()]

    def wait_rows(self, count):
        assert wait_until(lambda: len(self.rows()) >= count), f'only {len(self.rows())} lines'
        return self.rows()

    def processes(self):
        marker = str(self.hooks / 'machine_recorder.py').lower()
        return [p for p in bc.list_processes() if p.cmd and marker in p.cmd.lower() and '--run' in p.cmd]


def wait_until(condition, seconds=30.0):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


@pytest.fixture
def plugin(tmp_path, home):
    root = tmp_path / 'some folder' / 'plugin'
    shutil.copytree(HOOKS, root / 'hooks', ignore=shutil.ignore_patterns('tests', '__pycache__'))
    source = (root / 'hooks' / 'machine_recorder.py').read_text(encoding='utf-8')
    for name, value in SHORT.items():
        source, count = re.subn(rf'(?m)^{name} = .*$', f'{name} = {value}', source)
        assert count == 1, name
    (root / 'hooks' / 'machine_recorder.py').write_text(source, encoding='utf-8')
    (root / 'hooks' / 'machine_sample.py').write_text(FAKE_SAMPLE, encoding='utf-8')
    (tmp_path / 'cache').mkdir()
    plugin = Plugin(root, home, tmp_path / 'cache')
    yield plugin
    write_settings(home, '{}')
    left = [] if wait_until(lambda: not plugin.processes(), 20) else plugin.processes()
    for p in left:
        with contextlib.suppress(OSError):
            os.kill(p.pid, 9)
    assert left == [], 'a recorder process outlived its test'


@pytest.fixture
def session_process():
    """A process that stands for Claude Code; the test ends it to play a crash."""
    process = subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE)
    yield process
    process.kill()
    process.wait()
    process.stdin.close()


@pytest.mark.parametrize('text', [None, '{}', '{"machine_recorder": false}', '{"machine_recorder": "true"}', '{"mach'])
def test_off_starts_nothing_and_creates_nothing(plugin, text):
    if text is not None:
        write_settings(plugin.home, text)
    before = sorted(plugin.home.rglob('*'))
    plugin.run_hook(os.getpid())
    assert sorted(plugin.home.rglob('*')) == before and plugin.processes() == []


def test_a_project_file_cannot_turn_it_on(plugin, tmp_path, monkeypatch):
    project = tmp_path / 'project'
    turn_on(project)
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(project))
    plugin.run_hook(os.getpid())
    assert not plugin.folder.exists() and not (project / '.claude' / 'state').exists() and plugin.processes() == []


def test_the_hook_returns_while_the_detached_recorder_works(plugin, session_process):
    turn_on(plugin.home)
    seconds = plugin.run_hook(session_process.pid)
    rows = plugin.wait_rows(3)
    assert session_process.poll() is None
    assert seconds < 5, 'generous for a loaded machine; the measured value is below 1 s'
    assert Path(rows[0]['cwd']).samefile(plugin.folder), 'never the plugin folder: that would block its update'
    if WIN:
        assert (rows[0]['window'], rows[0]['console']) == (0, 0), 'no console, so no window'
        assert rows[0]['priority'] == subprocess.BELOW_NORMAL_PRIORITY_CLASS
    else:
        assert rows[0]['priority'] >= 10 and rows[0]['sid'] == rows[0]['pid'], 'its own session'
    found = plugin.processes()
    assert [p.pid for p in found] == [rows[0]['pid']], 'one process, no interpreter launcher left beside it'
    assert bc.is_recorder(found[0]), 'the background check recognizes the real command line: ' + found[0].cmd
    old = [p._replace(age_s=9e5) if p.pid == found[0].pid else p for p in bc.list_processes()]
    assert found[0].pid not in [p.pid for p in bc.find_orphans(old, 3600, os.getpid())]


def test_many_sessions_at_once_start_exactly_one_recorder(plugin, session_process):
    turn_on(plugin.home)
    hooks = [plugin.start_hook(session_process.pid) for _ in range(8)]
    for hook in hooks:
        out, _ = hook.communicate(b'{}', timeout=60)  # cmd may complain on stderr when launchers rewrite their cache together
        assert out == b'' and hook.returncode == 0
    plugin.wait_rows(5)
    assert wait_until(lambda: len(plugin.processes()) == 1), 'the losers end'
    time.sleep(1)
    rows = plugin.rows()
    assert len({r['pid'] for r in rows}) == 1 and [r['n'] for r in rows] == list(range(1, len(rows) + 1))


def test_it_outlives_the_grace_while_the_session_runs_and_ends_after_it_crashed(plugin, session_process):
    turn_on(plugin.home)
    plugin.run_hook(session_process.pid)
    plugin.wait_rows(1)
    time.sleep(4.5)  # one and a half graces
    assert len(plugin.processes()) == 1
    session_process.kill()
    crashed = time.monotonic()
    assert wait_until(lambda: not plugin.processes())
    assert time.monotonic() - crashed > 2, 'not before the grace'


def test_turning_it_off_ends_the_real_process_and_turning_it_on_starts_a_new_one(plugin, session_process):
    turn_on(plugin.home)
    plugin.run_hook(session_process.pid)
    first = plugin.wait_rows(1)[0]['pid']
    write_settings(plugin.home, '{}')
    assert wait_until(lambda: not plugin.processes(), 10)
    turn_on(plugin.home)
    plugin.run_hook(session_process.pid)
    assert wait_until(lambda: {r['pid'] for r in plugin.rows()} > {first})


def test_starts_that_race_with_the_end_never_leave_the_machine_without_a_recorder(plugin):
    """Starts without a known session, spaced by about one grace, so each comes when the recorder is deciding to end."""
    with open(plugin.hooks / 'background_check.py', 'a', encoding='utf-8') as f:  # the suite may itself run under Claude Code
        f.write('\n\ndef session_pid(by_pid, own_pid):\n    return None\n')
    turn_on(plugin.home)
    plugin.run_hook()
    plugin.wait_rows(1)
    for n in range(6):
        time.sleep(2.6 + 0.1 * n)
        plugin.run_hook()
        assert wait_until(lambda: len(plugin.processes()) == 1, 10)
        count = len(plugin.rows())
        assert wait_until(lambda: len(plugin.rows()) > count, 10), 'no recorder is writing after a session start'


IN_A_JOB = '''
import ctypes, subprocess, sys
from ctypes import wintypes
class Basic(ctypes.Structure):
    _fields_ = [('t', ctypes.c_int64 * 2), ('flags', wintypes.DWORD), ('ws', ctypes.c_size_t * 2), ('n', wintypes.DWORD),
                ('affinity', ctypes.c_size_t), ('p', wintypes.DWORD * 2)]
class Extended(ctypes.Structure):
    _fields_ = [('basic', Basic), ('io', ctypes.c_uint64 * 6), ('memory', ctypes.c_size_t * 4)]
k = ctypes.WinDLL('kernel32')
k.CreateJobObjectW.restype = k.GetCurrentProcess.restype = wintypes.HANDLE
k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
job, limits = k.CreateJobObjectW(None, None), Extended()
limits.basic.flags = 0x2000 | int(sys.argv[2])  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, and the breakaway permission
assert k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
assert k.AssignProcessToJobObject(job, k.GetCurrentProcess())
assert subprocess.run([sys.executable, '-I', sys.argv[1]], capture_output=True).stdout == b''
input()  # the job is closed, and its members are killed, when this process ends
'''


@pytest.mark.skipif(not WIN, reason='Job Objects are Windows only')
@pytest.mark.parametrize('breakaway_ok', [0, 0x800])
def test_in_a_job_that_kills_its_members_it_survives_only_if_the_job_lets_it_leave(plugin, session_process, monkeypatch,
                                                                                   breakaway_ok):
    turn_on(plugin.home)
    monkeypatch.setenv('CLAUDE_PID', str(session_process.pid))
    python = getattr(sys, '_base_executable', sys.executable)  # a virtual environment's launcher has a job of its own
    job = subprocess.Popen([python, '-c', IN_A_JOB, str(plugin.hooks / 'machine_recorder.py'), str(breakaway_ok)],
                           stdin=subprocess.PIPE)
    first = plugin.wait_rows(2)[0]['pid']
    assert len(plugin.processes()) == 1
    job.communicate(b'\n', timeout=30)
    if breakaway_ok:
        time.sleep(1)
        assert [p.pid for p in plugin.processes()] == [first]
    else:
        assert wait_until(lambda: not plugin.processes())
        plugin.run_hook(session_process.pid)
        assert wait_until(lambda: {r['pid'] for r in plugin.rows()} > {first}), 'the next session start replaces it'


def test_a_killed_recorder_is_replaced_at_the_next_start(plugin, session_process):
    turn_on(plugin.home)
    plugin.run_hook(session_process.pid)
    first = plugin.wait_rows(1)[0]['pid']
    os.kill(first, 9)
    assert wait_until(lambda: not plugin.processes())
    plugin.run_hook(session_process.pid)
    assert wait_until(lambda: {r['pid'] for r in plugin.rows()} > {first}), 'a dead recorder must not keep the lock'


def test_the_plugin_folder_can_be_replaced_while_it_records(plugin, session_process):
    turn_on(plugin.home)
    plugin.run_hook(session_process.pid)
    count = len(plugin.wait_rows(2))
    shutil.rmtree(plugin.hooks.parent)
    assert not plugin.hooks.exists()
    plugin.wait_rows(count + 5)


def test_run_by_hand_says_why_it_does_not_record(home):
    result = subprocess.run([sys.executable, '-I', str(HOOKS / 'machine_recorder.py'), '--run'], capture_output=True, text=True,
                            timeout=60)
    assert result.returncode == 1 and 'machine_recorder' in result.stderr and list(home.iterdir()) == []
