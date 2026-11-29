"""orion-run: machine-wide heavy-run lock, low priority and process-tree cleanup. Real processes, short children.

R1 one at a time, R2 no stale lock, R3 lock path, R4 priority, R5 tree cleanup, R6 exit codes and --wait-max,
R7 orion-mutate holds the same lock. Threat rows are at the bottom of the file (hostile holder file, spoofed
nesting, killed holder, Ctrl-C).
"""
import ctypes
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[2]
HOOKS = PLUGIN / 'hooks'
sys.path.insert(0, str(HOOKS))
import orion_run  # noqa: E402

# A venv's python.exe on Windows is a launcher that starts the real interpreter as a child: killing it would not
# kill orion-run, so the processes under test use the base interpreter.
PYTHON = getattr(sys, '_base_executable', sys.executable)
RUN = str(HOOKS / 'orion_run.py')
MUTATE = str(HOOKS / 'orion_mutate.py')
IS_WINDOWS = os.name == 'nt'
windows_only = pytest.mark.skipif(not IS_WINDOWS, reason='Windows Job Object behavior')
posix_only = pytest.mark.skipif(IS_WINDOWS, reason='POSIX signals and nice')
BELOW_NORMAL = 0x4000

# child: write the start time to argv[1], sleep argv[2] seconds, write the end time to argv[3]
HOLD = ('import sys,time\nopen(sys.argv[1],"w").write(repr(time.time()))\ntime.sleep(float(sys.argv[2]))\n'
        'open(sys.argv[3],"w").write(repr(time.time()))')
# child: start a grandchild that sleeps, write its pid to argv[1]; then sleep argv[2] seconds (0 = exit at once)
GRAND = ('import os,subprocess,sys,time\n'
         'g=subprocess.Popen([sys.executable,"-c","import time;time.sleep(120)"])\n'
         'open(sys.argv[1],"w").write(f"{g.pid} {os.getpid()}")\ntime.sleep(float(sys.argv[2]))')
PRINT_CLASS = ('import ctypes;k=ctypes.windll.kernel32;k.GetCurrentProcess.restype=ctypes.c_void_p;'
               'k.GetPriorityClass.argtypes=[ctypes.c_void_p];print(hex(k.GetPriorityClass(k.GetCurrentProcess())))')
PRINT_NICE = 'import os;print(os.getpriority(os.PRIO_PROCESS,0))'
PRIORITY_CHILD = ('import subprocess,sys\nexec(sys.argv[1])\n'
                  'print(subprocess.run([sys.executable,"-c",sys.argv[1]],capture_output=True,text=True).stdout.strip())')


@pytest.fixture
def lock_file(tmp_path):
    return tmp_path / 'heavy.lock'


@pytest.fixture
def started():
    """Every process the test starts, and every pid it records, is ended at teardown."""
    procs, pids = [], []
    yield procs, pids
    for pid in pids:
        kill_pid(pid)
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        for stream in (proc.stdout, proc.stderr):
            if stream:
                stream.close()


def base_env(lock_file, **extra):
    env = {k: v for k, v in os.environ.items() if k not in (orion_run.HELD_ENV, orion_run.LOCK_ENV)}
    env[orion_run.LOCK_ENV] = str(lock_file)
    env.update(extra)
    return env


def start_run(started, lock_file, command, *options, env=None, **popen):
    argv = [PYTHON, '-I', RUN, '--poll', '0.1', *options, '--', *command]
    if IS_WINDOWS:
        popen.setdefault('creationflags', subprocess.CREATE_NEW_PROCESS_GROUP)
    proc = subprocess.Popen(argv, env=env or base_env(lock_file), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, **popen)
    started[0].append(proc)
    return proc


def run_to_end(proc, timeout=20):
    out, err = proc.communicate(timeout=timeout)
    return proc.returncode, out, err


def wait_for(path, timeout=10):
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


def pid_alive(pid):
    if IS_WINDOWS:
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
    try:  # a zombie of ours counts as gone
        return Path(f'/proc/{pid}/stat').read_text().split()[2] != 'Z'
    except OSError:
        return True


def kill_pid(pid):
    try:
        if IS_WINDOWS:
            subprocess.run(['taskkill', '/F', '/PID', str(pid)], capture_output=True)
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def wait_gone(pid, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return not pid_alive(pid)


def script(tmp_path, name, source):
    path = tmp_path / name
    path.write_text(source, encoding='utf-8')
    return str(path)


def holder_pid(lock_file):
    return json.loads(wait_for(orion_run.holder_path(lock_file)))['pid']


def hold_command(tmp_path, name, seconds):
    return [PYTHON, script(tmp_path, 'hold.py', HOLD), str(tmp_path / f'{name}.start'), str(seconds),
            str(tmp_path / f'{name}.end')]


# ------------------------------------------------------------------------------------------------ R1

def test_r1_second_run_waits_and_never_overlaps(started, lock_file, tmp_path):
    first = start_run(started, lock_file, hold_command(tmp_path, 'a', 1.5), '--label', 'suite-a')
    wait_for(tmp_path / 'a.start')
    first_pid = holder_pid(lock_file)
    second = start_run(started, lock_file, hold_command(tmp_path, 'b', 0.2), '--label', 'suite-b')
    result_b = run_to_end(second)
    result_a = run_to_end(first)
    a_end = float(wait_for(tmp_path / 'a.end'))
    b_start = float(wait_for(tmp_path / 'b.start'))
    assert result_a[0] == 0 and result_b[0] == 0, (result_a, result_b)
    overlap = max(0.0, a_end - b_start)
    assert overlap == 0.0, f'b started {overlap:.3f} s before a ended'
    waiting = [line for line in result_b[2].splitlines() if 'waiting for the heavy-run lock' in line]
    assert len(waiting) == 1, result_b[2]  # the holder is printed once, not on every poll
    assert f'pid {first_pid}' in waiting[0] and "label 'suite-a'" in waiting[0] and 'started ' in waiting[0], waiting
    assert 'command: ' in waiting[0] and 'hold.py' in waiting[0], waiting


# ------------------------------------------------------------------------------------------------ R2

def test_r2_killed_holder_frees_the_lock_at_once(started, lock_file, tmp_path):
    pidfile = tmp_path / 'grand.pid'
    holder = start_run(started, lock_file, [PYTHON, script(tmp_path, 'grand.py', GRAND), str(pidfile), '60'])
    grand, child = (int(x) for x in wait_for(pidfile).split())
    started[1].extend([grand, child])  # SIGKILL of orion-run leaves its tree on POSIX (documented limit)
    holder.kill()  # TerminateProcess / SIGKILL: no handler runs
    holder.wait(timeout=10)
    began = time.monotonic()
    nxt = start_run(started, lock_file, [PYTHON, '-c', 'print("next")'], '--wait-max', '0')
    code, out, err = run_to_end(nxt)
    elapsed = time.monotonic() - began
    assert code == 0 and out.strip() == 'next', (code, out, err)
    assert elapsed < 8, elapsed


# ------------------------------------------------------------------------------------------------ R3

def test_r3_default_lock_path_is_in_the_profile_never_in_temp(monkeypatch, tmp_path):
    fake_temp = tmp_path / 'session-temp'
    fake_temp.mkdir()
    for name in ('TEMP', 'TMP', 'TMPDIR'):
        monkeypatch.setenv(name, str(fake_temp))
    monkeypatch.delenv(orion_run.LOCK_ENV, raising=False)
    path = orion_run.lock_path()
    home = Path(os.environ.get('LOCALAPPDATA') or Path.home()).resolve() if IS_WINDOWS else Path.home().resolve()
    assert fake_temp.resolve() not in path.resolve().parents
    assert Path(tempfile.gettempdir()).resolve() not in path.resolve().parents or home in Path(tempfile.gettempdir()).resolve().parents
    assert path.name == 'heavy-run.lock'


def test_r3_default_lock_path_is_the_exact_branch_of_this_platform(monkeypatch, tmp_path):
    """Windows: LOCALAPPDATA (else ~/AppData/Local); POSIX: XDG_STATE_HOME (else ~/.local/state). Both variables point
    to different folders, so the other platform's branch can never pass."""
    monkeypatch.delenv(orion_run.LOCK_ENV, raising=False)
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local-app-data'))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'xdg-state'))
    expected = (tmp_path / 'local-app-data' if IS_WINDOWS else tmp_path / 'xdg-state') / 'orion' / 'heavy-run.lock'
    assert orion_run.lock_path() == expected
    monkeypatch.delenv('LOCALAPPDATA')
    monkeypatch.delenv('XDG_STATE_HOME')
    fallback = Path.home() / 'AppData' / 'Local' if IS_WINDOWS else Path.home() / '.local' / 'state'
    assert orion_run.lock_path() == fallback / 'orion' / 'heavy-run.lock'


def test_r3_env_variable_overrides_the_path(monkeypatch, tmp_path):
    monkeypatch.setenv(orion_run.LOCK_ENV, str(tmp_path / 'x.lock'))
    assert orion_run.lock_path() == tmp_path / 'x.lock'


# ------------------------------------------------------------------------------------------------ R4

@windows_only
def test_r4_command_and_grandchild_run_below_normal(started, lock_file):
    proc = start_run(started, lock_file, [PYTHON, '-c', PRIORITY_CHILD, PRINT_CLASS])
    code, out, err = run_to_end(proc)
    assert code == 0, err
    assert out.split() == [hex(BELOW_NORMAL)] * 2, out


@posix_only
def test_r4_command_and_grandchild_are_niced(started, lock_file):
    expected = str(min(os.getpriority(os.PRIO_PROCESS, 0) + orion_run_nice(), 19))
    proc = start_run(started, lock_file, [PYTHON, '-c', PRIORITY_CHILD, PRINT_NICE])
    code, out, err = run_to_end(proc)
    assert code == 0, err
    assert out.split() == [expected] * 2, out


def orion_run_nice():
    import orion_mutate
    return orion_mutate.POSIX_NICE_INCREMENT


# ------------------------------------------------------------------------------------------------ R5

def test_r5_killing_orion_run_ends_the_whole_tree(started, lock_file, tmp_path):
    pidfile = tmp_path / 'grand.pid'
    proc = start_run(started, lock_file, [PYTHON, script(tmp_path, 'grand.py', GRAND), str(pidfile), '60'])
    grand = int(wait_for(pidfile).split()[0])
    started[1].append(grand)
    assert pid_alive(grand)
    began = time.monotonic()
    proc.terminate()  # Windows: TerminateProcess (no handler); POSIX: SIGTERM (handled)
    proc.wait(timeout=15)
    gone = wait_gone(grand, 5 if IS_WINDOWS else 12)
    assert gone, f'grandchild {grand} survived {time.monotonic() - began:.1f} s after orion-run was killed'


def test_r5_leftovers_do_not_outlive_a_normal_end(started, lock_file, tmp_path):
    pidfile = tmp_path / 'grand.pid'
    proc = start_run(started, lock_file, [PYTHON, script(tmp_path, 'grand.py', GRAND), str(pidfile), '0'])
    code, out, err = run_to_end(proc)
    grand = int(wait_for(pidfile).split()[0])
    started[1].append(grand)
    assert code == 0, err
    assert wait_gone(grand, 5), f'grandchild {grand} of a command that already exited is still running'


def test_r5_ctrl_c_style_interrupt_ends_the_tree_and_exits_130(started, lock_file, tmp_path):
    pidfile = tmp_path / 'grand.pid'
    proc = start_run(started, lock_file, [PYTHON, script(tmp_path, 'grand.py', GRAND), str(pidfile), '60'])
    grand = int(wait_for(pidfile).split()[0])
    started[1].append(grand)
    if IS_WINDOWS:
        os.kill(proc.pid, signal.CTRL_BREAK_EVENT)  # new process group: only orion-run gets it
    else:
        proc.send_signal(signal.SIGINT)
    code, out, err = run_to_end(proc)
    gone = wait_gone(grand, 5 if IS_WINDOWS else 12)
    assert code in (130, 3221225786 if IS_WINDOWS else 130), (code, err)  # Windows: handler may not run for CTRL_BREAK
    assert gone, f'grandchild {grand} survived the interrupt'


# ------------------------------------------------------------------------------------------------ R6

def test_r6_exit_code_and_output_pass_through(started, lock_file):
    code_cmd = 'import sys;print("out");sys.stderr.write("err\\n");sys.exit(7)'
    proc = start_run(started, lock_file, [PYTHON, '-c', code_cmd])
    code, out, err = run_to_end(proc)
    assert code == 7, (code, err)
    assert out.strip() == 'out' and 'err' in err


def test_r6_stdin_passes_through(started, lock_file):
    proc = start_run(started, lock_file, [PYTHON, '-c', 'import sys;print(sys.stdin.read().upper())'],
                     stdin=subprocess.PIPE)
    out, err = proc.communicate('abc', timeout=20)
    assert proc.returncode == 0 and out.strip() == 'ABC', (out, err)


def test_r6_wait_max_gives_up_with_75_naming_the_holder(started, lock_file, tmp_path):
    holder = start_run(started, lock_file, hold_command(tmp_path, 'a', 30), '--label', 'big-suite')
    wait_for(tmp_path / 'a.start')
    began = time.monotonic()
    waiter = start_run(started, lock_file, [PYTHON, '-c', 'print("never")'], '--wait-max', '0.02')
    code, out, err = run_to_end(waiter)
    elapsed = time.monotonic() - began
    assert code == 75, (code, err)
    assert out == '' and f'pid {holder.pid}' in err and "label 'big-suite'" in err and '--wait-max' in err, err
    assert elapsed < 9, elapsed


def test_r6_command_not_found_is_127_and_no_command_is_2(started, lock_file):
    missing = start_run(started, lock_file, ['no-such-command-orion-run-test'])
    assert run_to_end(missing)[0] == 127
    argv = [PYTHON, '-I', RUN, '--label', 'x']
    result = subprocess.run(argv, env=base_env(lock_file), capture_output=True, text=True, timeout=20)
    assert result.returncode == 2 and 'no command given' in result.stderr, result


def test_r6_invalid_wait_max_is_refused(started, lock_file):
    for value in ('-1', 'nan'):
        proc = start_run(started, lock_file, [PYTHON, '-c', 'pass'], '--wait-max', value)
        assert run_to_end(proc)[0] == 2, value


def mutate_wait_max(tmp_path, value):
    return subprocess.run([PYTHON, '-I', MUTATE, '--base', 'HEAD', '--wait-max', value], cwd=tmp_path,
                          capture_output=True, text=True, timeout=60, check=False)


def test_r6_orion_mutate_refuses_a_negative_or_nan_wait_max(tmp_path):
    for value in ('-1', 'nan'):
        result = mutate_wait_max(tmp_path, value)
        assert result.returncode == 2, (value, result)
        assert '--wait-max must be a number of minutes, 0 or more' in result.stderr, (value, result.stderr)


def test_r6_orion_mutate_wait_max_is_in_minutes(started, tmp_path):
    """0.05 minutes is 3 seconds of waiting behind a held lock, not 0.05 seconds and not 3 minutes."""
    lock = Path(os.environ[orion_run.LOCK_ENV])
    start_run(started, lock, hold_command(tmp_path, 'a', 30), '--label', 'other-suite', env=base_env(lock))
    wait_for(tmp_path / 'a.start')
    began = time.monotonic()
    result = mutate_wait_max(tmp_path, '0.05')
    elapsed = time.monotonic() - began
    assert result.returncode == 75, result
    assert elapsed >= 2.5, f'WAIT-MAX NOT IN MINUTES: gave up after {elapsed:.2f} s'
    assert elapsed < 30, elapsed


# ------------------------------------------------------------------------------------------------ R7

def make_repo(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git = ['git', '-c', 'user.email=t@t', '-c', 'user.name=t']
    (repo / 'm.py').write_text('def f(x):\n    return x + 1\n', encoding='utf-8')
    # a plain script, so the run needs no test framework in the interpreter under test
    (repo / 'test_m.py').write_text('import time\nfrom m import f\n\ntime.sleep(1.5)\nassert f(1) == 2\n', encoding='utf-8')
    subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
    subprocess.run([*git, 'add', '-A'], cwd=repo, check=True)
    subprocess.run([*git, 'commit', '-q', '-m', 'init'], cwd=repo, check=True)
    (repo / 'm.py').write_text('def f(x):\n    return x + 1\n\n\ndef g(x):\n    return x * 2\n', encoding='utf-8')
    return repo


def mutate_argv(*extra):
    return [PYTHON, '-I', MUTATE, '--base', 'HEAD', '--jobs', '1', '--max-mutants', '1',
            '--test-command', f'"{PYTHON}" test_m.py', *extra]


def test_r7_orion_mutate_waits_for_a_running_heavy_command(started, lock_file, tmp_path):
    repo = make_repo(tmp_path)
    holder = start_run(started, lock_file, hold_command(tmp_path, 'a', 30), '--label', 'other-suite')
    wait_for(tmp_path / 'a.start')
    result = subprocess.run(mutate_argv('--wait-max', '0'), cwd=repo, env=base_env(lock_file), capture_output=True,
                            text=True, timeout=30)
    assert result.returncode == 75, result
    assert f'pid {holder.pid}' in result.stderr and 'orion-mutate: gave up' in result.stderr, result.stderr


def test_r7_orion_mutate_holds_the_lock_for_its_whole_run(started, lock_file, tmp_path):
    repo = make_repo(tmp_path)
    mutate = subprocess.Popen(mutate_argv(), cwd=repo, env=base_env(lock_file), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
    started[0].append(mutate)
    holder_file = orion_run.holder_path(lock_file)
    info = json.loads(wait_for(holder_file))
    assert info['label'] == 'orion-mutate' and info['pid'] == mutate.pid, info
    time.sleep(0.5)  # the baseline test run sleeps 1.5 s: orion-mutate is still running now
    contender = start_run(started, lock_file, [PYTHON, '-c', 'print("x")'], '--wait-max', '0')
    code, out, err = run_to_end(contender)
    assert mutate.poll() is None, 'the mutation run ended before the contender tried'
    assert code == 75 and f'pid {mutate.pid}' in err and "label 'orion-mutate'" in err, (code, err)
    m_out, m_err = mutate.communicate(timeout=60)
    assert mutate.returncode == 0 and 'mutants=' in m_out, (m_out, m_err)
    assert not holder_file.exists()  # released: hint removed, lock free
    free = start_run(started, lock_file, [PYTHON, '-c', 'print("x")'], '--wait-max', '0')
    assert run_to_end(free)[0] == 0


def test_r7_orion_mutate_started_by_orion_run_nests_instead_of_deadlocking(started, lock_file, tmp_path):
    repo = make_repo(tmp_path)
    proc = start_run(started, lock_file, mutate_argv('--wait-max', '0'), cwd=repo)
    code, out, err = run_to_end(proc, timeout=60)
    assert code == 0 and 'mutants=' in out, (code, out, err)


# ------------------------------------------------------------------------------------------------ threats

def test_threat_hostile_holder_file_is_sanitized_and_never_trusted(tmp_path):
    lock = tmp_path / 'h.lock'
    hostile = {'pid': '1\x1b[2J', 'label': 'a\nb\x07' + 'x' * 3000, 'started': ['list'], 'command': {'k': 1}, 'extra': 1}
    orion_run.holder_path(lock).write_text(json.dumps(hostile), encoding='utf-8')
    info = orion_run.read_holder(lock)
    text = orion_run.describe_holder(info)
    assert all(ch.isprintable() for ch in text), repr(text)
    assert len(text) < 800 and set(info) == {'pid', 'label', 'started', 'command'}


def test_threat_garbage_holder_files_do_not_crash(tmp_path):
    lock = tmp_path / 'g.lock'
    for payload in (b'', b'\xff\xfe\x00', b'[1,2]', b'{"pid":', b'null', b'9' * 100000):
        orion_run.holder_path(lock).write_bytes(payload)
        info = orion_run.read_holder(lock)
        assert isinstance(info, dict)
        assert 'holder' in orion_run.describe_holder(info) or 'pid' in orion_run.describe_holder(info)


def test_threat_stale_holder_file_with_free_lock_is_ignored(started, lock_file):
    orion_run.holder_path(lock_file).write_text(json.dumps({'pid': 424242, 'label': 'ghost', 'started': 'x',
                                                             'command': 'y'}), encoding='utf-8')
    proc = start_run(started, lock_file, [PYTHON, '-c', 'print("ok")'], '--wait-max', '0')
    code, out, err = run_to_end(proc)
    assert code == 0 and out.strip() == 'ok' and 'ghost' not in err, (code, err)
    assert not orion_run.holder_path(lock_file).exists()  # removed at the end, before the unlock


def test_threat_spoofed_nesting_variable_does_not_bypass_a_held_lock(started, lock_file, tmp_path):
    holder = start_run(started, lock_file, hold_command(tmp_path, 'a', 30))
    wait_for(tmp_path / 'a.start')
    for claim in ('1', str(os.getpid()), 'garbage', ''):
        env = base_env(lock_file, **{orion_run.HELD_ENV: claim})
        proc = start_run(started, lock_file, [PYTHON, '-c', 'print("bypassed")'], '--wait-max', '0', env=env)
        code, out, err = run_to_end(proc)
        assert code == 75 and 'bypassed' not in out, (claim, code, err)
    assert holder.poll() is None


def test_threat_unusable_lock_path_is_a_clear_exit_2(started, tmp_path):
    folder_as_lock = tmp_path / 'is-a-folder'
    folder_as_lock.mkdir()
    proc = start_run(started, folder_as_lock, [PYTHON, '-c', 'pass'])
    code, out, err = run_to_end(proc)
    assert code == 2 and 'cannot open the heavy-run lock file' in err and orion_run.LOCK_ENV in err, (code, err)


def test_threat_argv_form_is_never_parsed_by_a_shell(started, lock_file):
    payload = 'a & echo injected ; $(echo injected) | more'
    proc = start_run(started, lock_file, [PYTHON, '-c', 'import sys;print(sys.argv[1])', payload])
    code, out, err = run_to_end(proc)
    assert code == 0 and out.strip() == payload, (out, err)


# ------------------------------------------------------------------------------------------------ isolation

PRINT_LOCK = 'import orion_run;print(orion_run.lock_path())'


def test_isolation_no_test_in_this_folder_can_reach_the_real_lock(request):
    """Every collected test of this folder runs with a private lock, in-process and in the subprocesses it starts
    (they inherit os.environ), so a CLI test never waits on another agent's real heavy run."""
    real = orion_run.default_lock_path()
    here = Path(__file__).resolve().parent
    for item in request.session.items:
        if here in Path(str(item.fspath)).resolve().parents or Path(str(item.fspath)).resolve().parent == here:
            assert 'isolated_heavy_lock' in item.fixturenames, f'REAL HEAVY LOCK REACHABLE from {item.nodeid}'
    inside = orion_run.lock_path()
    assert inside != real, f'REAL HEAVY LOCK REACHABLE in-process: {inside}'
    assert orion_run.HELD_ENV not in os.environ, 'REAL HEAVY LOCK REACHABLE: a nesting variable leaked into the tests'
    child = subprocess.run([PYTHON, '-I', '-c', f'import sys;sys.path.insert(0,{str(HOOKS)!r});{PRINT_LOCK}'],
                           env=dict(os.environ), capture_output=True, text=True, timeout=30, check=False)
    assert child.returncode == 0, child
    assert Path(child.stdout.strip()) != real, f'REAL HEAVY LOCK REACHABLE in a subprocess: {child.stdout.strip()}'
    assert Path(child.stdout.strip()) == inside
