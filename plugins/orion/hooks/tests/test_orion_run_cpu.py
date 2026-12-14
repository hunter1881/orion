"""orion-run step 1 of learned weights: whole-tree CPU seconds (`cpu_s`) and the command `key` in the telemetry row.

AC-1 cpu_s measured for the tree (null, never 0, when unknown); AC-7 no command text, path or argument in a row.
The POSIX path (getrusage delta) cannot run on Windows; it is covered here only by a mocked unit test.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOOKS))
import orion_run  # noqa: E402

PYTHON = getattr(sys, '_base_executable', sys.executable)
RUN = str(HOOKS / 'orion_run.py')
IS_WINDOWS = os.name == 'nt'
windows_only = pytest.mark.skipif(not IS_WINDOWS, reason='Windows Job Object accounting')

BUSY = 'import time\nt=time.process_time()\nwhile time.process_time()-t<1.0: pass'
# the CPU is burned in a grandchild; the parent only waits for it
GRAND_BUSY = ('import subprocess,sys\nsubprocess.run([sys.executable,"-c",sys.argv[1]])')


def run_cli(home, command, cwd=None, env_extra=None):
    env = dict(os.environ, ORION_RUN_HOME=str(home))
    env.pop('CLAUDE_PROJECT_DIR', None)
    env.update(env_extra or {})
    result = subprocess.run([PYTHON, '-I', RUN, '--', *command], env=env, capture_output=True, text=True,
                            timeout=60, cwd=cwd)
    path = Path(home) / '.claude' / 'state' / 'orion-run.jsonl'
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []
    return result, rows


@windows_only
def test_grandchild_cpu_is_counted(tmp_path):
    result, rows = run_cli(tmp_path, [PYTHON, '-c', GRAND_BUSY, BUSY])
    assert result.returncode == 0
    assert rows[-1]['cpu_s'] >= 0.5, rows[-1]


@windows_only
def test_a_sleeping_child_uses_little_cpu(tmp_path):
    _result, rows = run_cli(tmp_path, [PYTHON, '-c', 'import time;time.sleep(1)'])
    assert rows[-1]['cpu_s'] is not None and rows[-1]['cpu_s'] < 0.5, rows[-1]


@windows_only
def test_cpu_is_none_when_the_job_query_fails(monkeypatch):
    import orion_mutate as om
    monkeypatch.setattr(om, 'job_cpu_seconds', lambda job: None)
    usage = {}
    assert orion_run.run_command([PYTHON, '-c', 'pass'], usage=usage) == 0
    assert usage == {'cpu_s': None}


@windows_only
def test_job_cpu_seconds_returns_none_when_the_call_fails(monkeypatch):
    import orion_mutate as om

    class Failing:
        def QueryInformationJobObject(self, *args):  # noqa: N802 - mirrors the Win32 name
            return 0
    monkeypatch.setattr(om, '_kernel32', Failing())
    assert om.job_cpu_seconds(123) is None
    assert om.job_cpu_seconds(None) is None


def test_cpu_is_none_when_the_command_is_not_found(tmp_path):
    result, rows = run_cli(tmp_path, ['orion-no-such-command-xyz'])
    assert result.returncode == orion_run.EXIT_NOT_FOUND
    assert rows[-1]['cpu_s'] is None
    usage = {}
    assert orion_run.run_command(['orion-no-such-command-xyz'], usage=usage) == orion_run.EXIT_NOT_FOUND
    assert 'cpu_s' not in usage


def test_an_interrupted_run_leaves_cpu_unset(monkeypatch):
    def interrupted(self, *args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(subprocess.Popen, 'wait', interrupted)
    usage = {}
    with pytest.raises(KeyboardInterrupt):
        orion_run.run_command([PYTHON, '-c', 'pass'], usage=usage)
    assert 'cpu_s' not in usage


@pytest.mark.skipif(IS_WINDOWS, reason='mocks the POSIX branch only; the real path cannot run on Windows')
def test_posix_cpu_is_the_rusage_delta(monkeypatch):
    values = iter([10.0, 11.25])
    monkeypatch.setattr(orion_run, '_children_cpu_s', lambda: next(values))
    usage = {}
    assert orion_run.run_command([PYTHON, '-c', 'pass'], usage=usage) == 0
    assert usage['cpu_s'] == pytest.approx(1.25)


def test_run_command_still_returns_the_exit_code():
    assert orion_run.run_command([PYTHON, '-c', 'import sys;sys.exit(3)']) == 3


# ------------------------------------------------------------------------------------------------ key

def key_in(project, command, monkeypatch):
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(project))
    return orion_run.command_key(command)


def test_same_project_and_argv_give_the_same_key(tmp_path, monkeypatch):
    first = key_in(tmp_path, ['pytest', '-x', 'a'], monkeypatch)
    assert first == key_in(tmp_path, ['pytest', '-x', 'a'], monkeypatch)
    assert len(first) == 16 and int(first, 16) >= 0


def test_a_different_argument_or_project_changes_the_key(tmp_path, monkeypatch):
    (tmp_path / 'b').mkdir()
    base = key_in(tmp_path, ['pytest', 'a'], monkeypatch)
    assert key_in(tmp_path, ['pytest', 'b'], monkeypatch) != base
    assert key_in(tmp_path, ['pytest', 'a', ''], monkeypatch) != base
    assert key_in(tmp_path / 'b', ['pytest', 'a'], monkeypatch) != base


def test_words_are_nul_separated_not_concatenated(tmp_path, monkeypatch):
    assert key_in(tmp_path, ['ab', 'c'], monkeypatch) != key_in(tmp_path, ['a', 'bc'], monkeypatch)


def test_key_formula(tmp_path, monkeypatch):
    project = str(tmp_path.resolve())
    project = project.casefold() if IS_WINDOWS else project
    expected = hashlib.sha256('\0'.join([project, 'x', 'y']).encode()).hexdigest()[:16]
    assert key_in(tmp_path, ['x', 'y'], monkeypatch) == expected


@windows_only
def test_windows_project_path_is_case_folded(tmp_path, monkeypatch):
    folder = tmp_path / 'MixedCase'
    folder.mkdir()
    assert key_in(str(folder).upper(), ['x'], monkeypatch) == key_in(str(folder).lower(), ['x'], monkeypatch)


# ------------------------------------------------------------------------------------------------ AC-7

def test_ac7_a_row_holds_no_secret_argument_and_no_path(tmp_path):
    secret = 'sk-live-SECRET-token-12345'
    folder = tmp_path / 'private-folder-name'
    folder.mkdir()
    script = folder / 'job.py'
    script.write_text('pass', encoding='utf-8')
    _result, rows = run_cli(tmp_path / 'home', [PYTHON, str(script), '--token', secret], cwd=folder)
    text = json.dumps(rows[-1])
    assert secret not in text and 'private-folder-name' not in text and 'job.py' not in text
    assert str(tmp_path) not in text
    assert set(rows[-1]) >= {'cpu_s', 'key'} and len(rows[-1]['key']) == 16
