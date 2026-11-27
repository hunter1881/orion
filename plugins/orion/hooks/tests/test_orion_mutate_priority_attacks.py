"""Reviewer attacks on low-priority mutant jobs (stage ml-lowprio, 2026-11-27), kept as permanent tests."""
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOOKS))
import orion_mutate as om  # noqa: E402

windows_only = pytest.mark.skipif(os.name != 'nt', reason='Windows Job Object')
GIT = ['git', '-c', 'user.email=t@t', '-c', 'user.name=t']


@pytest.fixture
def state(monkeypatch):
    monkeypatch.setattr(om, 'LOW_PRIORITY', om.LOW_PRIORITY)
    monkeypatch.setattr(om, '_niced', None)
    monkeypatch.setattr(om, '_noted', set())


def refusing_kernel(real, seen):
    class Refuses:
        def __getattr__(self, name):
            return getattr(real, name)

        def SetInformationJobObject(self, job, info_class, pointer, size):
            flags = ctypes.cast(pointer, ctypes.POINTER(om._ExtendedLimits)).contents.BasicLimitInformation.LimitFlags
            if flags & om.JOB_OBJECT_LIMIT_PRIORITY_CLASS:
                return 0
            seen.append(flags)
            return real.SetInformationJobObject(job, info_class, pointer, size)
    return Refuses()


def alive(pid):
    out = subprocess.run(['tasklist', '/FI', f'PID eq {pid}', '/NH'], capture_output=True, text=True).stdout
    return str(pid) in out


@windows_only
def test_A1_retry_without_priority_keeps_kill_on_job_close(state, monkeypatch, tmp_path):
    """A child leaves a grandchild that outlives it; the run returns normally, close_job must kill the grandchild."""
    seen = []
    monkeypatch.setattr(om, '_kernel32', refusing_kernel(om._kernel32, seen))
    monkeypatch.setattr(om, 'LOW_PRIORITY', True)
    pidfile = tmp_path / 'gc.pid'
    code = ('import subprocess, sys, time\n'
            f'p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], '
            'stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
            f'open({str(pidfile)!r}, "w").write(str(p.pid))\n')
    status, out = om.run_command([sys.executable, '-c', code], str(tmp_path), None, 60, capture=False)
    assert status == 0, out
    assert seen and all(f & om.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE for f in seen), seen
    pid = int(pidfile.read_text())
    for _ in range(50):
        if not alive(pid):
            break
        time.sleep(0.1)
    assert not alive(pid), 'ORPHAN GRANDCHILD SURVIVED THE RETRY PATH'


@windows_only
def test_A2_refused_priority_from_many_threads_one_note_all_run(state, monkeypatch, capsys):
    monkeypatch.setattr(om, '_kernel32', refusing_kernel(om._kernel32, []))
    monkeypatch.setattr(om, 'LOW_PRIORITY', True)
    results = []

    def go():
        results.append(om.run_command([sys.executable, '-c', 'print(1)'], '.', None, 60, capture=True)[0])
    threads = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results == [0] * 6
    assert capsys.readouterr().out.count('could not set a low priority limit') == 1


PRINT_CLASS = ('import ctypes;k=ctypes.windll.kernel32;k.GetCurrentProcess.restype=ctypes.c_void_p;'
               'k.GetPriorityClass.argtypes=[ctypes.c_void_p];print(hex(k.GetPriorityClass(k.GetCurrentProcess())))')


@windows_only
def test_A3_normal_after_low_in_the_same_process_is_normal_again(state):
    om.apply_priority('low')
    low = om.run_command([sys.executable, '-c', PRINT_CLASS], '.', None, 60, capture=True)[1].strip()
    om.apply_priority('normal')
    normal = om.run_command([sys.executable, '-c', PRINT_CLASS], '.', None, 60, capture=True)[1].strip()
    own = ctypes.windll.kernel32
    own.GetCurrentProcess.restype = ctypes.c_void_p
    own.GetPriorityClass.argtypes = [ctypes.c_void_p]
    parent = own.GetPriorityClass(own.GetCurrentProcess())  # 'normal' = not lowered: same class as the caller
    assert int(low, 16) == 0x4000 and int(normal, 16) == parent, (low, normal, hex(parent))


def make_repo(tmp_path, setting):
    repo = tmp_path / 'repo'
    (repo / '.claude').mkdir(parents=True)
    (repo / '.claude' / 'orion.json').write_text(json.dumps({'mutate_priority': setting}))
    (repo / 'a.txt').write_text('x')
    for args in (['init', '-q'], ['add', '-A'], ['commit', '-qm', 'c']):
        subprocess.run([*GIT, *args], cwd=repo, check=True)
    return repo


@pytest.mark.parametrize('bad', ['IDLE', ' low', 0, {}, ['normal']])
def test_A4_bad_setting_exits_2_before_any_priority_change(state, tmp_path, monkeypatch, capsys, bad):
    repo = make_repo(tmp_path, bad)
    monkeypatch.chdir(repo)
    calls = []
    monkeypatch.setattr(om, 'apply_priority', calls.append)
    assert om.main(['--base', 'HEAD']) == 2
    assert calls == []
    assert 'mutate_priority' in capsys.readouterr().err + capsys.readouterr().out


def test_A5_flag_overrides_a_bad_setting(state, tmp_path, monkeypatch):
    """The flag wins: a bad setting is ignored when --priority is given (documented 'the flag wins')."""
    repo = make_repo(tmp_path, 'idle')
    monkeypatch.chdir(repo)
    calls = []
    monkeypatch.setattr(om, 'apply_priority', calls.append)
    assert om.main(['--base', 'HEAD', '--priority', 'normal']) == 0
    assert calls == ['normal']
