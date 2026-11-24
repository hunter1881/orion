"""Tests for hooks/split_task_gate.py: the Task line gate and the size warning for single tasks."""
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1]
GATE = HOOKS / 'split_task_gate.py'
REASON = 'reason: one file, mechanical'
sys.path.insert(0, str(HOOKS))
import split_task_gate  # noqa: E402  (in-process, so orion-mutate can prove it loads the copy under test)


@pytest.fixture
def run(monkeypatch, capsys):
    """run(prompt, project=None, agent=..., payload=None) -> (exit code, stdout, stderr); calls main() in-process."""
    def _run(prompt, project=None, agent='orion:software-engineer', payload=None):
        payload = payload if payload is not None else {'tool_name': 'Agent', 'tool_input': {'subagent_type': agent, 'prompt': prompt}}
        if project is None:
            monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
        else:
            monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(project))
        monkeypatch.setattr(sys, 'stdin', io.StringIO(payload if isinstance(payload, str) else json.dumps(payload)))
        rc = split_task_gate.main()
        captured = capsys.readouterr()
        return rc, captured.out, captured.err
    return _run


def warning(out):
    d = json.loads(out)
    assert set(d) == {'hookSpecificOutput'}
    h = d['hookSpecificOutput']
    assert h['hookEventName'] == 'PreToolUse' and 'permissionDecision' not in h
    return h['additionalContext']


def config(tmp_path, data):
    (tmp_path / '.claude').mkdir(exist_ok=True)
    (tmp_path / '.claude' / 'orion.json').write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')


def test_real_process_blocks_and_warns():
    """One real subprocess, as Claude Code starts the hook: the stdout/stderr/exit contract."""
    def cli(prompt):
        payload = {'tool_name': 'Agent', 'tool_input': {'subagent_type': 'orion:software-engineer', 'prompt': prompt}}
        r = subprocess.run([sys.executable, '-I', str(GATE)], input=json.dumps(payload), capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout, r.stderr
    assert cli('do it')[0] == 2 and 'Task: N of M' in cli('do it')[2]
    rc, out, _ = cli(f'Task: single, estimate: 9 files, 5 min, {REASON}')
    assert rc == 0 and '9 files (budget 5)' in warning(out)
    assert cli('Task: 1 of 2') == (0, '', '')


@pytest.mark.parametrize('prompt', ['Task: 2 of 3\nwork', 'Task: 1 of 1', '  Task: 3 of 3 (closing)'])
def test_split_passes_silently(run, prompt, tmp_path):
    assert run(prompt, tmp_path) == (0, '', '')


@pytest.mark.parametrize('prompt', ['do it', 'Task: 0 of 3', 'Task: 4 of 3', 'Task: single, reason: short',
                                    'Task: single, estimate: 2 files, 5 min, reason: short', 'see Task: 1 of 3 inline'])
def test_missing_or_invalid_task_line_blocks(run, prompt, tmp_path):
    rc, out, err = run(prompt, tmp_path)
    assert rc == 2 and out == '' and 'Task: N of M' in err and 'estimate' in err


def test_other_agents_and_tools_pass(run):
    assert run('x', agent='orion:architecture-reviewer')[0] == 0
    assert run('x', payload={'tool_name': 'Bash', 'tool_input': {'command': 'ls'}}) == (0, '', '')


@pytest.mark.parametrize('payload', ['', 'not json', '[]', '{"tool_name": "Agent", "tool_input": "x"}'])
def test_unreadable_input_passes(run, payload):
    assert run(None, payload=payload) == (0, '', '')


def test_within_budget_single_is_silent(run, tmp_path):
    assert run(f'Task: single, estimate: 5 files, 15 min, {REASON}', tmp_path) == (0, '', '')


def test_boundary_one_over_each_axis_warns_with_number_budget_and_fix(run, tmp_path):
    rc, out, err = run(f'Task: single, estimate: 6 files, 10 min, {REASON}', tmp_path)
    text = warning(out)
    assert rc == 0 and err == '' and '6 files (budget 5)' in text and 'min (budget' not in text
    assert 'Task: N of M' in text and 'correct the estimate' in text
    text = warning(run(f'Task: single, estimate: 3 files, 16 min, {REASON}', tmp_path)[1])
    assert '16 min (budget 15)' in text and 'files (budget' not in text


def test_both_axes_over_are_reported(run, tmp_path):
    text = warning(run(f'Task: single, estimate: 12 files, 40 min, {REASON}', tmp_path)[1])
    assert '12 files (budget 5)' in text and '40 min (budget 15)' in text and ' and ' in text


def test_old_format_warns_no_estimate(run, tmp_path):
    rc, out, _ = run(f'Task: single, {REASON}', tmp_path)
    text = warning(out)
    assert rc == 0 and 'without an estimate' in text and '5 files' in text and '15 min' in text
    assert 'Task: N of M' in text


def test_unparseable_estimate_warns_no_estimate(run, tmp_path):
    assert 'without an estimate' in warning(run(f'Task: single, estimate: small, {REASON}', tmp_path)[1])


def test_estimate_inside_reason_text_is_not_used(run, tmp_path):
    text = warning(run('Task: single, reason: bigger than estimate: 1 files, 1 min really', tmp_path)[1])
    assert 'without an estimate' in text


def test_split_line_wins_over_a_bad_single_line(run, tmp_path):
    assert run('Task: single, estimate: 99 files, 99 min, reason: nope nope nope\nTask: 1 of 2', tmp_path) == (0, '', '')


def test_budget_from_config(run, tmp_path):
    config(tmp_path, {'task_budget_min': 30, 'task_budget_files': 10})
    assert run(f'Task: single, estimate: 10 files, 30 min, {REASON}', tmp_path) == (0, '', '')
    text = warning(run(f'Task: single, estimate: 11 files, 31 min, {REASON}', tmp_path)[1])
    assert '11 files (budget 10)' in text and '31 min (budget 30)' in text


def test_each_budget_key_is_read_separately(run, tmp_path):
    config(tmp_path, {'task_budget_min': 5})
    text = warning(run(f'Task: single, estimate: 5 files, 6 min, {REASON}', tmp_path)[1])
    assert '6 min (budget 5)' in text and 'files (budget' not in text
    config(tmp_path, {'task_budget_files': 2})
    text = warning(run(f'Task: single, estimate: 3 files, 15 min, {REASON}', tmp_path)[1])
    assert '3 files (budget 2)' in text and 'min (budget' not in text


@pytest.mark.parametrize('data', [{'task_budget_min': 'x', 'task_budget_files': -1}, {'task_budget_min': 0, 'task_budget_files': True},
                                  {'task_budget_min': 2.5, 'task_budget_files': None}, '{broken', '[1, 2]', '"text"'])
def test_bad_config_falls_back_to_defaults(run, tmp_path, data):
    config(tmp_path, data)
    assert run(f'Task: single, estimate: 5 files, 15 min, {REASON}', tmp_path) == (0, '', '')
    text = warning(run(f'Task: single, estimate: 6 files, 16 min, {REASON}', tmp_path)[1])
    assert '6 files (budget 5)' in text and '16 min (budget 15)' in text


def test_project_dir_falls_back_to_payload_cwd(run, tmp_path):
    config(tmp_path, {'task_budget_files': 9})
    payload = {'tool_name': 'Agent', 'cwd': str(tmp_path),
               'tool_input': {'subagent_type': 'software-engineer', 'prompt': f'Task: single, estimate: 9 files, 1 min, {REASON}'}}
    assert run(None, payload=payload) == (0, '', '')


def test_huge_split_number_blocks_instead_of_crashing(run, tmp_path):
    """M3: a 5000-digit N/M raised ValueError (exit 1, non-blocking), so the gate failed open."""
    rc, out, err = run('Task: ' + '9' * 5000 + ' of ' + '9' * 5000, tmp_path)
    assert rc == 2 and 'Task: N of M' in err and 'Traceback' not in err


def test_huge_estimate_still_warns(run, tmp_path):
    rc, out, _ = run('Task: single, estimate: ' + '9' * 5000 + f' files, 5 min, {REASON}', tmp_path)
    assert rc == 0 and 'without an estimate' in warning(out)


def test_unexpected_error_in_gated_path_fails_closed(run, tmp_path, monkeypatch):
    monkeypatch.setattr(split_task_gate, 'split_ok', lambda prompt: 1 / 0)
    rc, out, err = run('Task: 1 of 2', tmp_path)
    assert rc == 2 and 'Task: N of M' in err
    assert run('x', agent='orion:architecture-reviewer') == (0, '', '')


@pytest.mark.parametrize('line', [
    f'Task: single, {REASON}, estimate: 2 files, 10 min',
    f'Task: single, estimate: 1 file, 5 mins, {REASON}',
    f'Task: single, estimate: 1 file, 5 minutes, {REASON}',
    f'Task: single, estimate: 10 min, 2 files, {REASON}',
    f'Task: single, estimate: 15 minutes, 5 files, {REASON}'])
def test_estimate_forms_in_budget_are_silent(run, tmp_path, line):
    assert run(line, tmp_path) == (0, '', '')


@pytest.mark.parametrize('line,found', [
    (f'Task: single, {REASON}, estimate: 9 files, 10 min', '9 files (budget 5)'),
    (f'Task: single, estimate: 30 mins, 2 files, {REASON}', '30 min (budget 15)'),
    (f'Task: single, estimate: 3 files, 40 minutes, {REASON}', '40 min (budget 15)')])
def test_estimate_forms_over_budget_warn(run, tmp_path, line, found):
    assert found in warning(run(line, tmp_path)[1])
