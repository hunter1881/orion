"""Low-priority test runs of orion-mutate (Windows: Job Object priority class; POSIX: nice and process group)."""
import ctypes
import os
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PLUGIN / 'hooks'))
import orion_mutate as om  # noqa: E402

GIT = ['git', '-c', 'user.email=t@t', '-c', 'user.name=t']
BELOW_NORMAL = 0x4000
PRINT_CLASS = ('import ctypes;k=ctypes.windll.kernel32;k.GetCurrentProcess.restype=ctypes.c_void_p;'
               'k.GetPriorityClass.argtypes=[ctypes.c_void_p];print(hex(k.GetPriorityClass(k.GetCurrentProcess())))')
CHILD_AND_GRANDCHILD = ('import subprocess, sys\n' + PRINT_CLASS + '\n'
                        'print(subprocess.run([sys.executable, "-c", ' + repr(PRINT_CLASS) + '], capture_output=True, '
                        'text=True).stdout.strip())')
CHILD_RAISES_ITS_OWN = ('import ctypes\nk = ctypes.windll.kernel32\nk.GetCurrentProcess.restype = ctypes.c_void_p\n'
                        'k.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]\n'
                        'k.SetPriorityClass(k.GetCurrentProcess(), 0x20)\n' + PRINT_CLASS)
windows_only = pytest.mark.skipif(os.name != 'nt', reason='Job Object priority class is Windows only')
posix_only = pytest.mark.skipif(os.name == 'nt', reason='os.getpriority and process groups are POSIX only')


@pytest.fixture
def fresh_priority_state(monkeypatch):
    monkeypatch.setattr(om, 'LOW_PRIORITY', om.LOW_PRIORITY)
    monkeypatch.setattr(om, '_niced', None)
    monkeypatch.setattr(om, '_noted', set())


def own_priority_class():
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.GetPriorityClass.argtypes = [ctypes.c_void_p]
    return kernel.GetPriorityClass(kernel.GetCurrentProcess())


def run_child(code):
    status, output = om.run_command([sys.executable, '-c', code], '.', None, 60, capture=True)
    assert status == 0, output
    return output.split()


@windows_only
def test_low_priority_reaches_child_and_grandchild(fresh_priority_state, monkeypatch):
    monkeypatch.setattr(om, 'LOW_PRIORITY', True)
    assert [int(v, 16) for v in run_child(CHILD_AND_GRANDCHILD)] == [BELOW_NORMAL, BELOW_NORMAL]


@windows_only
def test_child_cannot_raise_its_own_low_priority(fresh_priority_state, monkeypatch):
    monkeypatch.setattr(om, 'LOW_PRIORITY', True)
    assert [int(v, 16) for v in run_child(CHILD_RAISES_ITS_OWN)] == [BELOW_NORMAL]


@windows_only
def test_normal_priority_leaves_the_class_alone(fresh_priority_state, monkeypatch):
    monkeypatch.setattr(om, 'LOW_PRIORITY', False)
    assert [int(v, 16) for v in run_child(CHILD_AND_GRANDCHILD)] == [own_priority_class()] * 2


@windows_only
def test_refused_priority_limit_prints_one_note_and_the_run_continues(fresh_priority_state, monkeypatch, capsys):
    real = om._kernel32

    class RefusesPriority:
        def __getattr__(self, name):
            return getattr(real, name)

        def SetInformationJobObject(self, job, info_class, pointer, size):
            flags = ctypes.cast(pointer, ctypes.POINTER(om._ExtendedLimits)).contents.BasicLimitInformation.LimitFlags
            if flags & om.JOB_OBJECT_LIMIT_PRIORITY_CLASS:
                return 0
            return real.SetInformationJobObject(job, info_class, pointer, size)

    monkeypatch.setattr(om, '_kernel32', RefusesPriority())
    monkeypatch.setattr(om, 'LOW_PRIORITY', True)
    for _ in range(2):
        assert run_child('print("ran")') == ['ran']
    assert capsys.readouterr().out.count('could not set a low priority limit') == 1


@posix_only
def test_low_priority_child_inherits_the_lowered_nice(fresh_priority_state):
    om.apply_priority('low')
    nice = int(run_child('import os; print(os.getpriority(os.PRIO_PROCESS, 0))')[0])
    assert nice >= om.POSIX_NICE_INCREMENT


@posix_only
@pytest.mark.skipif(sys.version_info < (3, 11), reason='process_group needs Python 3.11+')
def test_low_priority_job_has_its_own_group_but_is_not_a_session_leader(fresh_priority_state, monkeypatch):
    monkeypatch.setattr(om, 'LOW_PRIORITY', True)
    code = 'import os; print(os.getsid(0) == os.getpid(), os.getpgrp() == os.getpid())'
    assert run_child(code) == ['False', 'True']


def test_group_options_depend_on_priority_and_python_version():
    assert om.posix_group_kwargs(True, (3, 11)) == {'process_group': 0}
    assert om.posix_group_kwargs(True, (3, 10)) == {'start_new_session': True}
    assert om.posix_group_kwargs(False, (3, 12)) == {'start_new_session': True}


def test_apply_priority_lowers_nice_once_per_process(fresh_priority_state):
    calls = []
    om.apply_priority('low', nice=calls.append)
    om.apply_priority('low', nice=calls.append)
    assert calls == [om.POSIX_NICE_INCREMENT] and om.LOW_PRIORITY is True
    om.apply_priority('normal', nice=calls.append)
    assert om.LOW_PRIORITY is False and calls == [om.POSIX_NICE_INCREMENT]


def test_apply_priority_failure_is_one_note_and_normal_priority(fresh_priority_state, capsys):
    def denied(_):
        raise PermissionError('not permitted')

    om.apply_priority('low', nice=denied)
    om.apply_priority('low', nice=denied)
    assert om.LOW_PRIORITY is False
    assert capsys.readouterr().out.count('could not lower the process priority (not permitted)') == 1


def test_flag_wins_over_setting_and_default_is_low():
    assert om.resolve_priority(None, {}) == 'low'
    assert om.resolve_priority(None, {'mutate_priority': 'normal'}) == 'normal'
    assert om.resolve_priority('low', {'mutate_priority': 'normal'}) == 'low'
    assert om.resolve_priority('normal', {'mutate_priority': 'low'}) == 'normal'


@pytest.mark.parametrize('bad', ['idle', 'LOW', '', 5, True, None, ['low']])
def test_invalid_priority_setting_is_a_usage_error(bad):
    with pytest.raises(om.UsageError, match='mutate_priority'):
        om.resolve_priority(None, {'mutate_priority': bad})


def test_priority_flag_only_accepts_low_or_normal():
    assert om.parse_args(['--base', 'x', '--priority', 'normal']).priority == 'normal'
    assert om.parse_args(['--base', 'x']).priority is None
    with pytest.raises(SystemExit):
        om.parse_args(['--base', 'x', '--priority', 'idle'])


def test_run_applies_the_setting_and_the_flag_wins(tmp_path, monkeypatch, fresh_priority_state):
    repo = tmp_path / 'repo'
    (repo / '.claude').mkdir(parents=True)
    (repo / '.claude' / 'orion.json').write_text('{"mutate_priority": "normal"}')
    (repo / 'a.txt').write_text('x')
    subprocess.run([*GIT, 'init', '-q'], cwd=repo, check=True)
    subprocess.run([*GIT, 'add', '-A'], cwd=repo, check=True)
    subprocess.run([*GIT, 'commit', '-qm', 'c'], cwd=repo, check=True)
    monkeypatch.chdir(repo)
    seen = []
    monkeypatch.setattr(om, 'apply_priority', seen.append)
    assert om.main(['--base', 'HEAD']) == 0
    assert om.main(['--base', 'HEAD', '--priority', 'low']) == 0
    assert seen == ['normal', 'low']


def test_default_is_low_priority_with_nice_ten_in_a_fresh_process():
    code = f'import sys; sys.path.insert(0, {str(PLUGIN / "hooks")!r}); import orion_mutate as m; print(m.LOW_PRIORITY, m.POSIX_NICE_INCREMENT)'
    out = subprocess.run([sys.executable, '-I', '-c', code], capture_output=True, text=True, check=True).stdout
    assert out.split() == ['True', '10']
