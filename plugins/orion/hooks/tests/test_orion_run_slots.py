"""orion-run in heavy_run_mode `slots`: the wiring (CLI flags, mode switch, exit codes through the real CLI, holder hint,
nesting, xdist environment and telemetry). Real processes, short children. The lock, admission and weight logic have
their own test files (test_run_locks, test_run_admission, test_run_slots)."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOOKS))
import orion_run  # noqa: E402
import run_locks  # noqa: E402

# A venv's python.exe on Windows is a launcher that starts the real interpreter as a child: killing it would not
# kill orion-run, so the processes under test use the base interpreter.
PYTHON = getattr(sys, '_base_executable', sys.executable)
RUN = str(HOOKS / 'orion_run.py')
IS_WINDOWS = os.name == 'nt'
BUDGET = min(4, os.cpu_count() or 1)

SLEEP = 'import time;time.sleep({seconds})'
# child: write "<name> <pid>" files so the test can see who runs; then sleep
HOLD = ('import sys,time,os\nopen(sys.argv[1],"w").write(str(os.getpid()))\ntime.sleep(float(sys.argv[2]))')
PRINT_ENV = 'import os;print("HELD=" + os.environ.get("ORION_HEAVY_LOCK_HELD", ""))'
# stands in for pytest: `python -m pytest ...` run in a folder holding this file imports it and prints the xdist variable
FAKE_PYTEST = 'import os\nprint("XDIST=" + os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS", "unset"))\n'
# parent command that starts a nested orion-run (argv: orion_run.py path, "slots" or "serial", an empty home folder)
NESTED = '''
import os, subprocess, sys
env = dict(os.environ)
if sys.argv[2] == "serial":
    env["ORION_RUN_HOME"] = sys.argv[3]
r = subprocess.run([sys.executable, "-I", sys.argv[1], "--wait-max", "0", "--", sys.executable, "-c", "print(1+1)"],
                   env=env, capture_output=True, text=True, timeout=30)
print("rc=%d" % r.returncode)
print("nested-out=" + r.stdout.strip())
print(r.stderr.strip())
'''


@pytest.fixture
def started():
    procs = []
    yield procs
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        for stream in (proc.stdout, proc.stderr):
            if stream:
                stream.close()


@pytest.fixture
def home(isolated_run_home):
    """The private orion-run home, with slots mode switched on in its user config."""
    write_user_config(isolated_run_home, {'heavy_run_mode': 'slots', 'cpu_slots': BUDGET})
    return isolated_run_home


def write_user_config(home_dir, data):
    target = Path(home_dir) / '.claude' / 'orion.json'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')


def telemetry_rows(home_dir):
    path = Path(home_dir) / '.claude' / 'state' / 'orion-run.jsonl'
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []


def start(started, command, *options, env=None):
    argv = [PYTHON, '-I', RUN, '--poll', '0.1', *options, '--', *command]
    kwargs = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WINDOWS else {}
    proc = subprocess.Popen(argv, env=env or dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            **kwargs)
    started.append(proc)
    return proc


def finish(proc, timeout=30):
    out, err = proc.communicate(timeout=timeout)
    return proc.returncode, out, err


def run_cli(*options, command=(PYTHON, '-c', 'pass'), env=None, cwd=None, timeout=30):
    argv = [PYTHON, '-I', RUN, '--poll', '0.1', *options, '--', *command]
    result = subprocess.run(argv, env=env or dict(os.environ), capture_output=True, text=True, timeout=timeout, cwd=cwd)
    return result.returncode, result.stdout, result.stderr


def wait_for(path, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = Path(path).read_text(encoding='utf-8')
        except OSError:
            text = ''
        if text:
            return text
        time.sleep(0.03)
    raise AssertionError(f'{path} was not written within {timeout} s')


def hold_command(tmp_path, name, seconds):
    script = tmp_path / 'hold.py'
    script.write_text(HOLD, encoding='utf-8')
    return [PYTHON, str(script), str(tmp_path / f'{name}.pid'), str(seconds)]


def holder_file():
    return orion_run.holder_path(orion_run.lock_path())


# ------------------------------------------------------------------------------------------------ AC-10: exit 75 and flags

def test_slots_timeout_exits_75_through_the_real_cli(home, started, tmp_path):
    first = start(started, hold_command(tmp_path, 'a', 6), '--exclusive')
    wait_for(tmp_path / 'a.pid')
    code, _out, err = run_cli('--wait-max', '0', '--cpu', '1')
    assert code == 75, err
    assert 'gave up' in err and 'Fix:' in err
    first.kill()


def test_a_shared_run_does_not_wait_for_another_shared_run(home, started, tmp_path):
    first = start(started, hold_command(tmp_path, 'a', 6), '--cpu', '1')
    wait_for(tmp_path / 'a.pid')
    code, out, err = run_cli('--wait-max', '0', '--cpu', '1', command=[PYTHON, '-c', 'print("second-ran")'])
    assert code == 0 and 'second-ran' in out, err
    first.kill()


@pytest.mark.parametrize('flags, fragment', [(['--cpu', '0'], '--cpu must be a whole number'),
                                             (['--cpu', 'x'], '--cpu must be a whole number'),
                                             (['--cpu', '2.5'], '--cpu must be a whole number'),
                                             (['--ram', '-1'], '--ram must be a number'),
                                             (['--ram', 'nan'], '--ram must be a number'),
                                             (['--ram', 'lots'], '--ram must be a number')])
def test_invalid_flag_values_exit_2_with_the_reason(home, flags, fragment):
    code, _out, err = run_cli(*flags)
    assert code == 2 and fragment in err


def test_flags_in_serial_mode_are_ignored_with_one_note(isolated_run_home):
    code, out, err = run_cli('--cpu', '3', '--exclusive', command=[PYTHON, '-c', 'print("ran")'])
    assert code == 0 and 'ran' in out
    assert err.count('only apply in heavy_run_mode "slots"') == 1 and '--cpu and --exclusive' in err


def test_usage_and_help_name_the_new_flags(isolated_run_home):
    result = subprocess.run([PYTHON, '-I', RUN, '--help'], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0
    for flag in ('--cpu N', '--ram GB', '--exclusive'):
        assert flag in result.stdout
    code, _out, err = run_cli(command=[])  # no command after `--`
    assert code == 2 and '--cpu N' in err


def test_settings_notes_are_printed_once(isolated_run_home):
    write_user_config(isolated_run_home, {'heavy_run_mode': 'turbo', 'cpu_slots': -3})
    code, _out, err = run_cli()
    assert code == 0
    assert err.count('heavy_run_mode in') == 1 and err.count('cpu_slots in') == 1, err


def test_garbage_user_config_never_crashes(isolated_run_home):
    write_user_config(isolated_run_home, '{not json')
    code, _out, err = run_cli()
    assert code == 0 and 'is not valid JSON' in err


def test_project_config_cannot_switch_slots_on(isolated_run_home, tmp_path):
    project = tmp_path / 'project'
    (project / '.claude').mkdir(parents=True)
    (project / '.claude' / 'orion.json').write_text('{"heavy_run_mode": "slots"}', encoding='utf-8')
    env = dict(os.environ, CLAUDE_PROJECT_DIR=str(project))
    code, _out, _err = run_cli(env=env)
    assert code == 0
    assert telemetry_rows(isolated_run_home)[0]['mode'] == 'serial'


# ------------------------------------------------------------------------------------------------ holder hint

def test_exclusive_run_writes_the_holder_hint_and_removes_it(home, started, tmp_path):
    proc = start(started, hold_command(tmp_path, 'a', 3), '--exclusive', '--label', 'big-run')
    wait_for(tmp_path / 'a.pid')
    info = json.loads(wait_for(holder_file()))
    assert info['label'] == 'big-run' and str(info['pid']).isdigit()
    assert finish(proc)[0] == 0
    assert not holder_file().exists()


def test_shared_run_does_not_write_the_holder_hint(home, started, tmp_path):
    proc = start(started, hold_command(tmp_path, 'a', 2), '--cpu', '1')
    wait_for(tmp_path / 'a.pid')
    assert not holder_file().exists()
    assert finish(proc)[0] == 0


def test_older_version_waiter_names_the_exclusive_slots_holder(home, started, tmp_path):
    """An older orion-run only knows the legacy lock and the holder file: it must be able to name who holds it."""
    start(started, hold_command(tmp_path, 'a', 6), '--exclusive', '--label', 'slots-big')
    wait_for(tmp_path / 'a.pid')
    serial_home = tmp_path / 'serial-home'
    serial_home.mkdir()
    code, _out, err = run_cli('--wait-max', '0', env=dict(os.environ, ORION_RUN_HOME=str(serial_home)))
    assert code == 75 and "label 'slots-big'" in err


# ------------------------------------------------------------------------------------------------ nesting

def nested_parent(tmp_path, nested_mode):
    script = tmp_path / 'nested.py'
    script.write_text(NESTED, encoding='utf-8')
    empty = tmp_path / 'empty-home'
    empty.mkdir(exist_ok=True)
    return [PYTHON, str(script), RUN, nested_mode, str(empty)]


@pytest.mark.parametrize('parent_flags', [['--exclusive'], ['--cpu', '1']], ids=['exclusive-parent', 'shared-parent'])
@pytest.mark.parametrize('nested_mode', ['slots', 'serial'])
def test_a_command_started_by_a_slots_run_does_not_wait_for_its_parent(home, tmp_path, parent_flags, nested_mode):
    command = nested_parent(tmp_path, nested_mode)
    code, out, err = run_cli('--wait-max', '0', *parent_flags, command=command)
    assert code == 0, err
    assert 'rc=0' in out and 'nested-out=2' in out, out


def test_held_env_names_the_orion_run_process_in_slots_mode(home, tmp_path):
    code, out, _err = run_cli('--cpu', '1', command=[PYTHON, '-c', PRINT_ENV])
    assert code == 0 and out.strip().startswith('HELD=') and out.strip()[5:].isdigit()


def test_marker_exists_and_is_locked_only_while_a_shared_run_lives(home, started, tmp_path):
    proc = start(started, hold_command(tmp_path, 'a', 3), '--cpu', '1')
    child_pid = wait_for(tmp_path / 'a.pid')
    markers = list(run_locks.slots_dir().glob('held-*.lock'))
    assert len(markers) == 1
    pid = markers[0].name[len('held-'):-len('.lock')]
    assert orion_run._marker_locked(orion_run.lock_path(), pid)
    assert pid != child_pid
    assert finish(proc)[0] == 0
    assert not list(run_locks.slots_dir().glob('held-*.lock'))
    assert not orion_run._marker_locked(orion_run.lock_path(), pid)


@pytest.mark.parametrize('spoof', ['999999', '../held-1', '12 ', 'x' * 30, '١٢٣'])
def test_spoofed_pid_without_a_locked_marker_does_not_skip(home, started, tmp_path, spoof):
    start(started, hold_command(tmp_path, 'a', 8), '--exclusive')
    wait_for(tmp_path / 'a.pid')
    code, _out, err = run_cli('--wait-max', '0', '--cpu', '1', env=dict(os.environ, **{orion_run.HELD_ENV: spoof}))
    assert code == 75, err


def test_spoofed_pid_with_an_unlocked_marker_file_does_not_skip(home, started, tmp_path):
    start(started, hold_command(tmp_path, 'a', 8), '--exclusive')
    wait_for(tmp_path / 'a.pid')
    (run_locks.slots_dir() / 'held-424242.lock').write_bytes(b'')  # a stale file: nobody holds it
    for options in (['--cpu', '1'], []):
        env = dict(os.environ, **{orion_run.HELD_ENV: '424242'})
        if not options:  # serial mode too (the wait-max 0 run asks the legacy lock only)
            env['ORION_RUN_HOME'] = str(tmp_path)
        code, _out, err = run_cli('--wait-max', '0', *options, env=env)
        assert code == 75, err


def test_spoofed_pid_naming_a_stale_holder_file_does_not_skip_in_slots_mode(home):
    """The holder file names the claimed pid but the lock is free: not a live holder, so no skip is granted by the file."""
    holder_file().write_text(json.dumps({'pid': 777, 'label': 'x', 'started': 'x', 'command': 'x'}), encoding='utf-8')
    os.environ[orion_run.HELD_ENV] = '777'
    try:
        assert not orion_run._nested_in_slots_mode(orion_run.lock_path())
    finally:
        del os.environ[orion_run.HELD_ENV]


def test_killed_slots_run_leaves_nothing_that_counts(home, started, tmp_path):
    proc = start(started, hold_command(tmp_path, 'a', 30), '--exclusive')
    wait_for(tmp_path / 'a.pid')
    proc.kill()
    proc.wait(timeout=10)
    code, out, err = run_cli('--wait-max', '0.05', '--exclusive', command=[PYTHON, '-c', 'print("after-kill")'])
    assert code == 0 and 'after-kill' in out, err


# ------------------------------------------------------------------------------------------------ AC-7 xdist

def fake_pytest_dir(tmp_path):
    folder = tmp_path / 'fakepytest'
    folder.mkdir(exist_ok=True)
    (folder / 'pytest.py').write_text(FAKE_PYTEST, encoding='utf-8')
    return folder


def test_ac7_xdist_auto_gets_the_granted_cpu_count(home, tmp_path):
    folder = fake_pytest_dir(tmp_path)
    write_user_config(home, {'heavy_run_mode': 'slots', 'cpu_slots': BUDGET})
    code, out, err = run_cli(command=[PYTHON, '-m', 'pytest', '-n', 'auto', 'test_x.py'], cwd=folder)
    granted = max(1, BUDGET // 2)
    assert code == 0 and f'XDIST={granted}' in out, (out, err)
    assert telemetry_rows(home)[0]['cpu'] == granted


def test_ac7_an_xdist_value_set_by_the_caller_is_kept(home, tmp_path):
    folder = fake_pytest_dir(tmp_path)
    env = dict(os.environ, PYTEST_XDIST_AUTO_NUM_WORKERS='1')  # below the grant: kept (a value above it is capped)
    code, out, _err = run_cli(command=[PYTHON, '-m', 'pytest', '-n', 'auto', 'test_x.py'], cwd=folder, env=env)
    assert code == 0 and 'XDIST=1' in out


def test_ac7_fixed_worker_count_gets_the_cap_and_serial_mode_none(home, tmp_path):
    folder = fake_pytest_dir(tmp_path)
    code, out, _err = run_cli(command=[PYTHON, '-m', 'pytest', '-n', '2', 'test_x.py'], cwd=folder)
    assert code == 0 and 'XDIST=2' in out  # every shared pytest run is capped (round-1 decision M2)
    serial_home = tmp_path / 'serial-home'
    serial_home.mkdir()
    code, out, _err = run_cli(command=[PYTHON, '-m', 'pytest', '-n', 'auto', 'test_x.py'], cwd=folder,
                              env=dict(os.environ, ORION_RUN_HOME=str(serial_home)))
    assert code == 0 and 'XDIST=unset' in out


# ------------------------------------------------------------------------------------------------ AC-9 telemetry

FIELDS = {'ts', 'label', 'mode', 'cpu', 'ram_gb', 'exclusive', 'wait_s', 'run_s', 'exit', 'reason', 'cpu_s', 'peak_ram_gb',
          'commit_free_gb', 'key', 'wait_by'}


def test_ac9_slots_run_appends_one_row_with_every_field(home):
    code, _out, _err = run_cli('--cpu', '2', '--ram', '1.5', '--label', 'my-run',
                               command=[PYTHON, '-c', 'import sys;sys.exit(3)'])
    assert code == 3
    rows = telemetry_rows(home)
    assert len(rows) == 1 and set(rows[0]) == FIELDS
    row = rows[0]
    assert (row['label'], row['mode'], row['cpu'], row['ram_gb'], row['exclusive'], row['exit']) == \
           ('my-run', 'slots', 2, 1.5, False, 3)
    assert row['ts'].endswith('+00:00') and row['wait_s'] >= 0 and row['run_s'] >= 0


def test_ac9_serial_run_appends_one_row(isolated_run_home):
    code, _out, _err = run_cli('--label', 'plain', command=[PYTHON, '-c', 'pass'])
    assert code == 0
    rows = telemetry_rows(isolated_run_home)
    assert len(rows) == 1 and set(rows[0]) == FIELDS
    assert (rows[0]['mode'], rows[0]['exclusive'], rows[0]['exit']) == ('serial', True, 0)


def test_ac9_a_timeout_is_recorded_with_its_wait(home, started, tmp_path):
    start(started, hold_command(tmp_path, 'a', 6), '--exclusive')
    wait_for(tmp_path / 'a.pid')
    code, _out, _err = run_cli('--wait-max', '0', '--cpu', '1')
    assert code == 75
    row = telemetry_rows(home)[-1]
    assert row['exit'] == 75 and row['run_s'] == 0.0


def test_ac9_rows_append(home):
    for _ in range(2):
        assert run_cli()[0] == 0
    assert len(telemetry_rows(home)) == 2


@pytest.mark.parametrize('how', ['file-instead-of-folder', 'folder-instead-of-file'])
def test_ac9_a_telemetry_write_failure_never_fails_the_run(isolated_run_home, tmp_path, how):
    blocked = tmp_path / 'blocked-home'
    blocked.mkdir()
    if how == 'file-instead-of-folder':
        (blocked / '.claude').write_text('a file where the folder should be', encoding='utf-8')
    else:
        (blocked / '.claude' / 'state' / 'orion-run.jsonl').mkdir(parents=True)
    code, out, _err = run_cli(command=[PYTHON, '-c', 'print("still-ran")'], env=dict(os.environ, ORION_RUN_HOME=str(blocked)))
    assert code == 0 and 'still-ran' in out


def test_ac9_write_telemetry_swallows_errors(monkeypatch, tmp_path):
    (tmp_path / 'a-file').write_text('x', encoding='utf-8')
    monkeypatch.setenv('ORION_RUN_HOME', str(tmp_path / 'a-file'))  # a file as home: no folder can be made in it
    orion_run.write_telemetry({'a': 1})  # must not raise
    monkeypatch.setattr(orion_run, 'telemetry_file', lambda: (_ for _ in ()).throw(RuntimeError('no home')))
    orion_run.write_telemetry({'a': 1})


# ------------------------------------------------------------------------------------------------ R1 M1: no starvation

class SharedStream:
    """A stream of overlapping 1-slot shared runs (one starts every 0.3 s and holds 1 s), so the legacy lock is always
    held shared while it runs. Every run it started is killed at stop()."""

    def __init__(self, started, tmp_path):
        import threading
        self.started, self.tmp_path = started, tmp_path
        self.stop_event = threading.Event()
        self.count = 0
        self.thread = threading.Thread(target=self._feed, daemon=True)

    def _feed(self):
        while not self.stop_event.is_set():
            start(self.started, [PYTHON, '-c', 'import time;time.sleep(1.0)'], '--cpu', '1', '--wait-max', '0.5')
            self.count += 1
            self.stop_event.wait(0.3)

    def __enter__(self):
        self.thread.start()
        time.sleep(2.0)  # the stream is running and overlapping before the waiter arrives
        return self

    def __exit__(self, *exc):
        self.stop_event.set()
        self.thread.join(10)


def serial_project(tmp_path):
    project = tmp_path / 'serial-project'
    (project / '.claude').mkdir(parents=True)
    (project / '.claude' / 'orion.json').write_text(json.dumps({'heavy_run_mode': 'serial'}), encoding='utf-8')
    return project


def test_serial_forced_run_is_not_starved_by_a_shared_stream(home, started, tmp_path):
    project = serial_project(tmp_path)
    env = dict(os.environ, CLAUDE_PROJECT_DIR=str(project))
    with SharedStream(started, tmp_path):
        began = time.monotonic()
        code, out, err = run_cli('--wait-max', '0.1', command=[PYTHON, '-c', 'print("serial-ran")'], env=env,
                                 cwd=str(project))
        waited = time.monotonic() - began
    assert code != 75, f'STARVED: the serial waiter gave up after {waited:.1f} s while shared runs kept starting'
    assert code == 0 and 'serial-ran' in out, err
    assert waited < 4.0, waited
    print(f'M1: serial-forced run started after {waited:.2f} s inside a stream of shared runs')


def test_orion_mutate_lock_path_is_not_starved_by_a_shared_stream(home, started, tmp_path, monkeypatch):
    import orion_mutate
    monkeypatch.setattr(orion_mutate, 'main', lambda argv=None: 0)  # the lock path only, no mutation run
    with SharedStream(started, tmp_path):
        began = time.monotonic()
        code = orion_mutate.main_locked(['--base', 'HEAD', '--wait-max', '0.1'])
        waited = time.monotonic() - began
    assert code != 75, f'STARVED: orion-mutate gave up after {waited:.1f} s while shared runs kept starting'
    assert code == 0 and waited < 4.0, waited


def test_waiting_ticket_is_exclusive_and_dropped_on_timeout(home, started, tmp_path):
    first = start(started, hold_command(tmp_path, 'a', 6), '--exclusive')
    wait_for(tmp_path / 'a.pid')
    seen = {}

    def probe():
        with run_locks.admission(run_locks.slots_dir()):
            seen['tickets'] = run_locks.live_tickets(run_locks.slots_dir())

    import threading
    with pytest.raises(orion_run.LockTimeout):
        timer = threading.Timer(0.3, probe)
        timer.start()
        with orion_run.heavy_lock('waiter', 'cmd', wait_max_s=0.8, poll_s=0.1, stream=open(os.devnull, 'w')):
            pass
    timer.join()
    assert [t.info.get('exclusive') for t in seen['tickets']] == [True]
    assert seen['tickets'][0].info.get('label') == 'waiter'
    assert not list(run_locks.slots_dir().glob('ticket-*.lock'))
    first.kill()


def test_unusable_slots_folder_keeps_the_serial_wait_with_a_note(isolated_run_home, started, tmp_path):
    slots = run_locks.slots_dir()
    slots.parent.mkdir(parents=True, exist_ok=True)
    slots.write_text('not a folder', encoding='utf-8')
    first = start(started, hold_command(tmp_path, 'a', 6))  # serial mode: the plain exclusive lock
    wait_for(tmp_path / 'a.pid')
    stream = __import__('io').StringIO()
    with pytest.raises(orion_run.LockTimeout):
        with orion_run.heavy_lock('waiter', 'cmd', wait_max_s=0.3, poll_s=0.1, stream=stream):
            pass
    text = stream.getvalue()
    assert text.count('could not queue in the slots folder') == 1 and 'waiting for the heavy-run lock held by' in text
    first.kill()


# ------------------------------------------------------------------------------------------------ R1 M2: xdist cap

def xdist_seen(out):
    return out.split('XDIST=', 1)[1].split()[0] if 'XDIST=' in out else 'no output'


def test_m2a_cpu_override_with_xdist_auto_caps_the_workers(home, tmp_path):
    folder = fake_pytest_dir(tmp_path)
    code, out, err = run_cli('--cpu', '1', command=[PYTHON, '-m', 'pytest', '-n', 'auto', 'test_x.py'], cwd=folder)
    assert code == 0, err
    assert xdist_seen(out) == '1', f'UNCAPPED XDIST with --cpu 1: child saw {xdist_seen(out)}'


def test_m2b_ini_addopts_auto_is_weighed_and_capped(home, tmp_path):
    folder = fake_pytest_dir(tmp_path)
    (folder / 'pytest.ini').write_text('[pytest]\naddopts = -n auto\n', encoding='utf-8')
    code, out, err = run_cli(command=[PYTHON, '-m', 'pytest', 'test_x.py'], cwd=folder)
    granted = max(1, BUDGET // 2)
    assert code == 0, err
    assert xdist_seen(out) == str(granted), f'UNCAPPED XDIST with ini addopts: child saw {xdist_seen(out)}'
    assert telemetry_rows(home)[0]['cpu'] == granted


def test_m2b_pytest_addopts_env_auto_is_capped(home, tmp_path):
    folder = fake_pytest_dir(tmp_path)
    env = dict(os.environ, PYTEST_ADDOPTS='-n auto')
    code, out, err = run_cli(command=[PYTHON, '-m', 'pytest', 'test_x.py'], cwd=folder, env=env)
    assert code == 0, err
    seen = xdist_seen(out)
    assert seen == str(max(1, BUDGET // 2)), f'UNCAPPED XDIST with PYTEST_ADDOPTS: child saw {seen}'


def test_m2c_equals_form_is_weighed(home, tmp_path):
    folder = fake_pytest_dir(tmp_path)
    code, out, err = run_cli(command=[PYTHON, '-m', 'pytest', '-n=2', 'test_x.py'], cwd=folder)
    assert code == 0, err
    assert telemetry_rows(home)[0]['cpu'] == 2, f"WRONG SLOTS for -n=2: {telemetry_rows(home)[0]['cpu']}"


def test_m2d_a_caller_value_above_the_grant_is_capped(home, tmp_path):
    folder = fake_pytest_dir(tmp_path)
    env = dict(os.environ, PYTEST_XDIST_AUTO_NUM_WORKERS='64')
    code, out, err = run_cli(command=[PYTHON, '-m', 'pytest', '-n', 'auto', 'test_x.py'], cwd=folder, env=env)
    assert code == 0, err
    assert xdist_seen(out) == str(max(1, BUDGET // 2)), f'CALLER XDIST KEPT: child saw {xdist_seen(out)}'


@pytest.mark.parametrize('value', ['0', '-3', 'many', ''])
def test_m2d_an_invalid_caller_value_gets_the_grant(home, tmp_path, value):
    folder = fake_pytest_dir(tmp_path)
    env = dict(os.environ, PYTEST_XDIST_AUTO_NUM_WORKERS=value)
    code, out, err = run_cli(command=[PYTHON, '-m', 'pytest', '-n', 'auto', 'test_x.py'], cwd=folder, env=env)
    assert code == 0 and xdist_seen(out) == str(max(1, BUDGET // 2)), (out, err)


def test_m2_exclusive_and_non_pytest_runs_are_not_capped(home, tmp_path):
    folder = fake_pytest_dir(tmp_path)
    code, out, err = run_cli('--exclusive', command=[PYTHON, '-m', 'pytest', '-n', 'auto', 'test_x.py'], cwd=folder)
    assert code == 0 and xdist_seen(out) == 'unset', (out, err)


# ------------------------------------------------------------------------------------------------ R1 m4, m5, m6

def test_m4_ram_above_the_total_exits_2_with_the_reason(home):
    code, _out, err = run_cli('--wait-max', '0', '--ram', '100000')
    assert code == 2, f'NO RAM LIMIT: --ram 100000 gave exit {code}'
    assert 'above the total RAM of this machine' in err


def test_m4_margin_above_the_total_is_clamped_with_a_note(home):
    write_user_config(home, {'heavy_run_mode': 'slots', 'cpu_slots': BUDGET, 'ram_margin_gb': 100000})
    code, _out, err = run_cli('--wait-max', '0', '--cpu', '1')
    assert 'ram_margin_gb' in err and 'above the total RAM' in err, f'MARGIN NOT CLAMPED: {err.strip()[-200:]}'
    assert code == 75, err  # the clamped margin (the whole RAM) still cannot be met: the run waits, never crashes


WRITER = r"""
import sys
sys.path.insert(0, sys.argv[1])
import orion_run
for i in range(int(sys.argv[3])):
    orion_run.write_telemetry({'writer': sys.argv[2], 'i': i, 'pad': 'x' * 300})
"""


def test_m5_concurrent_telemetry_rows_are_whole(home, tmp_path):
    writers, rows_each = 6, 150
    procs = [subprocess.Popen([PYTHON, '-I', '-c', WRITER, str(HOOKS), str(n), str(rows_each)], env=dict(os.environ))
             for n in range(writers)]
    for proc in procs:
        assert proc.wait(timeout=60) == 0
    path = Path(home) / '.claude' / 'state' / 'orion-run.jsonl'
    lines = path.read_bytes().split(b'\n')
    assert lines[-1] == b''
    good = 0
    for line in lines[:-1]:
        try:
            json.loads(line)
            good += 1
        except ValueError:
            pass
    assert good == len(lines) - 1 == writers * rows_each, \
        f'TORN OR LOST ROWS: {good} whole of {len(lines) - 1} lines, {writers * rows_each} written'


def test_m6_reason_is_in_the_row_and_in_the_waiting_message(home, started, tmp_path):
    code, _out, _err = run_cli('--cpu', '1', command=[PYTHON, '-c', 'pass'])
    assert code == 0 and telemetry_rows(home)[0]['reason'] == '--cpu 1'
    first = start(started, hold_command(tmp_path, 'a', 6), '--exclusive')
    wait_for(tmp_path / 'a.pid')
    code, _out, err = run_cli('--wait-max', '0', '--cpu', '1')
    assert code == 75 and 'this run needs 1 slots' in err and ': --cpu 1)' in err, err
    first.kill()


def test_stale_marker_of_a_killed_run_is_swept(home):
    slots = run_locks.slots_dir()
    slots.mkdir(parents=True, exist_ok=True)
    marker = slots / 'held-99999.lock'
    marker.write_text('')
    past = time.time() - 60
    os.utime(marker, (past, past))
    code, _out, err = run_cli('--cpu', '1')
    assert code == 0, err
    assert not marker.exists()


# ------------------------------------------------------------------------------------------ hint for an unknown command

def hint_lines(err):
    return [line for line in err.splitlines() if 'not a known test runner' in line]


@pytest.mark.parametrize('flags', [(), ('--ram', '0')], ids=['no flags', 'ram only'])
def test_unknown_command_gets_one_hint_line_and_nothing_else_changes(home, flags):
    code, out, err = run_cli(*flags, command=[PYTHON, '-c', 'import sys;print("out");sys.exit(3)'])
    assert (code, out) == (3, 'out\n')
    assert err.splitlines() == [orion_run.UNKNOWN_COMMAND_HINT]
    assert err.startswith('orion-run: ') and '--cpu N' in err and '--ram GB' in err


@pytest.mark.parametrize('flags', [('--cpu', '1'), ('--cpu', str(BUDGET)), ('--cpu', str(BUDGET + 1)), ('--exclusive',)],
                         ids=['cpu 1', 'cpu at budget', 'cpu above budget', 'exclusive'])
def test_no_hint_when_the_caller_declared_the_weight(home, flags):
    code, _out, err = run_cli(*flags)
    assert code == 0 and not hint_lines(err), err


def test_no_hint_in_serial_mode(isolated_run_home):
    code, _out, err = run_cli()
    assert code == 0 and not hint_lines(err), err


@pytest.mark.parametrize('args', [(), ('-m', 'slow'), ('test_x.py',), ('--version',)],
                         ids=['full suite', 'slow tests', 'shared run', 'listing flag'])
def test_no_hint_for_a_known_test_runner(home, tmp_path, args):
    code, _out, err = run_cli(command=[PYTHON, '-m', 'pytest', *args], cwd=fake_pytest_dir(tmp_path))
    assert code == 0 and not hint_lines(err), err


def test_no_hint_for_a_heavy_command_of_the_project(home, tmp_path):
    project = tmp_path / 'project'
    write_user_config(project, {'heavy_commands': ['render-all']})  # <project>/.claude/orion.json
    env = dict(os.environ, CLAUDE_PROJECT_DIR=str(project))
    code, _out, err = run_cli(command=[PYTHON, '-c', 'pass', 'render-all'], env=env)
    assert code == 0 and not hint_lines(err), err
    assert telemetry_rows(home)[0]['exclusive'] is True


def test_no_hint_from_a_nested_run(home, tmp_path):
    other_home = tmp_path / 'other-home'
    other_home.mkdir()
    code, out, err = run_cli('--exclusive', command=[PYTHON, '-c', NESTED, RUN, 'slots', str(other_home)])
    assert code == 0 and 'rc=0' in out, (out, err)
    assert not hint_lines(out) and not hint_lines(err), (out, err)


# ------------------------------------------------------------------------------------------ wait causes in the telemetry

def test_wait_by_of_a_run_that_waited_adds_up_to_wait_s(home, started, tmp_path):
    start(started, hold_command(tmp_path, 'a', 2), '--exclusive')
    wait_for(tmp_path / 'a.pid')
    code, _out, err = run_cli('--cpu', '1', '--label', 'waiter')
    assert code == 0, err
    row = next(r for r in telemetry_rows(home) if r['label'] == 'waiter')
    assert list(row['wait_by']) == ['lock'] and row['wait_by']['lock'] > 0.5, row
    assert row['wait_by']['lock'] == round(row['wait_by']['lock'], 3)
    assert -0.002 <= row['wait_s'] - sum(row['wait_by'].values()) < 1.0, row  # the tries, start-up and one 0.1 s poll


def test_wait_by_is_empty_for_a_run_that_did_not_wait(home):
    assert run_cli('--cpu', '1', '--ram', '0')[0] == 0
    assert telemetry_rows(home)[0]['wait_by'] == {}


def test_wait_by_is_recorded_when_the_run_gives_up(home, started, tmp_path):
    start(started, hold_command(tmp_path, 'a', 8), '--exclusive')
    wait_for(tmp_path / 'a.pid')
    assert run_cli('--wait-max', '0.01', '--cpu', '1')[0] == 75
    row = telemetry_rows(home)[-1]
    assert row['exit'] == 75 and list(row['wait_by']) == ['lock'] and 0.4 <= row['wait_by']['lock'] <= row['wait_s'] + 0.002


def test_wait_by_is_recorded_when_the_wait_is_interrupted(home, started, tmp_path, monkeypatch):
    start(started, hold_command(tmp_path, 'a', 8), '--exclusive')
    wait_for(tmp_path / 'a.pid')
    real_sleep = time.sleep

    def interrupted_sleep(_seconds):
        real_sleep(0.3)
        raise KeyboardInterrupt

    monkeypatch.setattr(time, 'sleep', interrupted_sleep)
    code = orion_run.main(['--cpu', '1', '--', PYTHON, '-c', 'pass'])
    monkeypatch.setattr(time, 'sleep', real_sleep)
    row = telemetry_rows(home)[-1]
    assert code == row['exit'] == 130 and row['run_s'] == 0.0
    assert list(row['wait_by']) == ['lock'] and 0.25 <= row['wait_by']['lock'] <= row['wait_s'] + 0.002


def test_wait_by_is_null_in_serial_mode(isolated_run_home):
    assert run_cli()[0] == 0
    assert telemetry_rows(isolated_run_home)[0]['wait_by'] is None


def test_wait_by_is_null_for_a_nested_run(home, tmp_path):
    code, out, err = run_cli('--exclusive', '--label', 'parent', command=nested_parent(tmp_path, 'slots'))
    assert code == 0 and 'rc=0' in out, (out, err)
    nested, parent = telemetry_rows(home)
    assert parent['label'] == 'parent' and parent['wait_by'] == {}
    assert nested['mode'] == 'slots' and nested['wait_by'] is None


# ------------------------------------------------------------------------------------------ hint for a badly sized run

def sized(**changes):
    """size_hint of a run that fits its declaration (2 CPU, 4 GB, 10 s, budget 4, 32 GB machine) with the changes."""
    values = dict(cpu=2, ram_gb=4.0, cpu_budget=4, total_gb=32.0, margin_gb=2.0, exit_code=0, run_s=10.0,
                  cpu_s=20.0, peak_ram_gb=4.0)
    values.update(changes)
    return orion_run.size_hint(**values)


def advice(line):
    return line.split('next time declare ')[1].rstrip('.')


def test_size_hint_is_silent_for_a_run_that_fits():
    assert sized() is None


def test_size_hint_ram_above_at_the_limit_and_below_it():
    assert advice(sized(peak_ram_gb=5.0)) == '--cpu 2 --ram 5'
    assert sized(peak_ram_gb=4.999) is None
    assert advice(sized(ram_gb=1.4, peak_ram_gb=2.4)) == '--cpu 2 --ram 2.5'  # 2.4 - 1.4 is below 1.0 in binary floats
    assert advice(sized(peak_ram_gb=5.001, exit_code=1, run_s=0.5, cpu_s=None)) == '--cpu 2 --ram 5.5'  # any exit, any length


def test_size_hint_cores_above_at_the_limit_and_below_it():
    assert sized(cpu_s=30.0) is None  # exactly 1.0 above is not "more than"
    assert advice(sized(cpu_s=30.01)) == '--cpu 4 --ram 4'
    assert advice(sized(cpu_s=30.01, exit_code=1)) == '--cpu 4 --ram 4'
    assert sized(cpu_s=39.9, run_s=9.999) is None


def test_size_hint_ram_below_at_the_limit_and_below_it():
    assert advice(sized(peak_ram_gb=2.0)) == '--cpu 2 --ram 2'
    assert advice(sized(peak_ram_gb=1.2)) == '--cpu 2 --ram 1.5'
    assert sized(peak_ram_gb=2.001) is None
    assert sized(peak_ram_gb=2.0, run_s=9.999, cpu_s=None) is None
    assert sized(peak_ram_gb=2.0, exit_code=1) is None


def test_size_hint_never_suggests_a_lower_cpu():
    assert sized(cpu=4, cpu_s=1.0) is None
    assert advice(sized(cpu=4, cpu_s=1.0, peak_ram_gb=1.0)) == '--cpu 4 --ram 1'


def test_size_hint_both_options_and_the_wording():
    line = sized(cpu_s=34.0, peak_ram_gb=5.2)
    assert line == ('orion-run: note: this run measured 5.2 GB peak committed memory (declared 4 GB) and 3.4 cores on '
                    'average (declared 2); next time declare --cpu 4 --ram 5.5.')


@pytest.mark.parametrize('changes', [{'peak_ram_gb': None, 'cpu_s': None}, {'peak_ram_gb': None},
                                     {'cpu_s': None}, {'run_s': 0.0}], ids=['both null', 'no peak', 'no cpu', 'no time'])
def test_size_hint_a_null_measurement_skips_its_rule(changes):
    assert sized(**changes) is None


def test_size_hint_null_peak_keeps_the_cpu_rule_and_the_reverse():
    assert advice(sized(peak_ram_gb=None, cpu_s=35.0)) == '--cpu 4 --ram 4'
    assert advice(sized(cpu_s=None, peak_ram_gb=6.0)) == '--cpu 2 --ram 6'


@pytest.mark.parametrize('changes', [{'cpu_s': 41.0}, {'peak_ram_gb': 31.8, 'total_gb': 31.9},
                                     {'peak_ram_gb': 40.0, 'cpu_s': 35.0}],
                         ids=['cores above the budget', 'rounded RAM above the total', 'peak above the total'])
def test_size_hint_says_exclusive_when_the_figure_cannot_be_declared(changes):
    line = sized(**changes)
    assert advice(line) == '--exclusive (above the CPU budget, or above the total RAM with the margin)', line
    assert '--cpu' not in line and '--ram' not in line


def test_size_hint_at_the_budget_and_total_is_still_declared():
    assert advice(sized(cpu_s=40.0)) == '--cpu 4 --ram 4'
    assert advice(sized(peak_ram_gb=30.0)) == '--cpu 2 --ram 30'  # plus the margin of 2: exactly the total
    assert advice(sized(peak_ram_gb=30.001)).startswith('--exclusive ')
    assert advice(sized(ram_gb=30.5, peak_ram_gb=30.5, cpu_s=35.0)).startswith('--exclusive ')  # kept RAM counts
    assert advice(sized(peak_ram_gb=40.0, total_gb=None)) == '--cpu 2 --ram 40'


def size_lines(err):
    return [line for line in err.splitlines() if 'next time declare' in line]


def run_main_measuring(monkeypatch, capfd, flags, code=3, peak=3.2, raises=None):
    """A real slots run through main(), with the measured peak replaced (POSIX measures none)."""
    real_run = orion_run.run_command

    def measured(command, child_env=None, usage=None):
        result = real_run(command, child_env, usage)
        usage['peak_ram_gb'] = peak
        if raises:
            raise raises
        return result

    monkeypatch.setattr(orion_run, 'run_command', measured)
    script = f'import sys;print("out");sys.exit({code})'
    result = orion_run.main([*flags, '--', PYTHON, '-c', script])
    out, err = capfd.readouterr()
    return result, out.replace('\r', ''), err


def test_a_badly_sized_shared_run_prints_one_line_and_nothing_else_changes(home, monkeypatch, capfd):
    code, out, err = run_main_measuring(monkeypatch, capfd, ['--cpu', '1', '--ram', '0'])
    assert (code, out) == (3, 'out\n')
    assert err.splitlines() == ['orion-run: note: this run measured 3.2 GB peak committed memory (declared 0 GB); '
                                'next time declare --cpu 1 --ram 3.5.']
    assert telemetry_rows(home)[-1]['peak_ram_gb'] == 3.2


@pytest.mark.parametrize('flags', [('--exclusive',), ('--cpu', str(BUDGET + 1))], ids=['exclusive', 'above budget'])
def test_no_size_hint_for_an_exclusive_run(home, monkeypatch, capfd, flags):
    code, _out, err = run_main_measuring(monkeypatch, capfd, [*flags, '--ram', '0'])
    assert code == 3 and not size_lines(err), err


def test_no_size_hint_in_serial_mode(isolated_run_home, monkeypatch, capfd):
    code, _out, err = run_main_measuring(monkeypatch, capfd, [])
    assert code == 3 and not size_lines(err), err


def test_no_size_hint_for_an_interrupted_run(home, monkeypatch, capfd):
    code, _out, err = run_main_measuring(monkeypatch, capfd, ['--cpu', '1', '--ram', '0'], raises=KeyboardInterrupt)
    assert code == 130 and not size_lines(err), err


def test_no_size_hint_from_a_nested_run(home, monkeypatch, capfd):
    monkeypatch.setattr(orion_run, '_nested_in_slots_mode', lambda lock: True)
    code, _out, err = run_main_measuring(monkeypatch, capfd, ['--cpu', '1', '--ram', '0'])
    assert code == 3 and telemetry_rows(home)[-1]['wait_by'] is None and not size_lines(err), err


def test_a_failing_size_hint_keeps_the_exit_code_and_the_row(home, monkeypatch, capfd):
    def broken(**_values):
        raise RuntimeError('boom')

    monkeypatch.setattr(orion_run, 'size_hint', broken)
    code, out, err = run_main_measuring(monkeypatch, capfd, ['--cpu', '1', '--ram', '0'])
    assert (code, out, err) == (3, 'out\n', '')
    assert telemetry_rows(home)[-1]['exit'] == 3


def follow_the_hint(home, monkeypatch, capfd, *, ram, peak, cores, total=32.0):
    """A real slots run declaring --cpu 2 --ram `ram` through main(), made to look 60 s long with `cores` cores on
    average and `peak` GB on a `total` GB machine; returns the advised options and the Weight they give next time."""
    real_run = orion_run.run_command

    def measured(command, child_env=None, usage=None):
        result = real_run(command, child_env, usage)
        usage['run_start'] -= 60.0
        usage.update(cpu_s=60.0 * cores, peak_ram_gb=peak)
        return result

    monkeypatch.setattr(orion_run, 'run_command', measured)
    monkeypatch.setattr(orion_run, 'total_ram_gb', lambda: total)
    monkeypatch.setattr(orion_run, 'read_commit_free_gb', lambda: None)
    import run_admission
    monkeypatch.setattr(run_admission, 'read_available_ram_gb', lambda: 100.0)  # this run itself is always admitted
    command = [PYTHON, '-c', 'pass']
    assert orion_run.main(['--cpu', '2', '--ram', ram, '--', *command]) == 0
    lines = size_lines(capfd.readouterr()[1])
    assert len(lines) == 1, lines
    options = advice(lines[0])
    if options.startswith('--exclusive'):
        return options, None
    settings, project_config = orion_run.load_run_settings(str(home))
    weight, problem = orion_run.slots_weight(command, orion_run.parse_args(options.split()), settings, project_config)
    assert problem is None, problem
    return options, weight


@pytest.mark.skipif(BUDGET < 4, reason='needs a budget of 4 slots')
@pytest.mark.parametrize('ram, peak, cores, next_cpu, next_ram', [('8', 8.0, 3.5, 4, 8.0), ('0', 3.2, 1.0, 2, 3.5)],
                         ids=['only the cores were off', 'only the RAM was off'])
def test_following_the_hint_gives_a_shared_run_of_that_size(home, monkeypatch, capfd, ram, peak, cores, next_cpu,
                                                            next_ram):
    options, weight = follow_the_hint(home, monkeypatch, capfd, ram=ram, peak=peak, cores=cores)
    assert weight is not None and not weight.exclusive, options
    assert (weight.cpu, weight.ram_gb) == (next_cpu, next_ram), f'NEXT WEIGHT LOSES THE HINT: {options}'


@pytest.mark.parametrize('ram, peak, cores', [('8', 30.2, 2.0), ('30.5', 30.5, 3.5)],
                         ids=['peak near the total', 'kept RAM near the total'])
def test_the_hint_never_suggests_ram_that_cannot_be_admitted(home, monkeypatch, capfd, ram, peak, cores):
    options, _weight = follow_the_hint(home, monkeypatch, capfd, ram=ram, peak=peak, cores=cores)
    assert options.startswith('--exclusive'), f'SUGGESTED RAM CAN NEVER BE ADMITTED: {options}'
