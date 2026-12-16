"""Tests for hooks/split_task_gate.py: the Task line gate and the size warning for single tasks."""
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1]
GATE = HOOKS / 'split_task_gate.py'
REASON = 'reason: one file, mechanical'
LINES = '\nRisk: Medium (trigger: test)\nTests: touched area only\n'
sys.path.insert(0, str(HOOKS))
import split_task_gate  # noqa: E402  (in-process, so orion-mutate can prove it loads the copy under test)


@pytest.fixture
def run(monkeypatch, capsys):
    """run(prompt, project=None, agent=..., payload=None, lines=True; the Risk and Tests lines are appended unless lines=False) -> (exit code, stdout, stderr); calls main() in-process."""
    def _run(prompt, project=None, agent='orion:software-engineer', payload=None, lines=True):
        prompt = prompt + LINES if lines and isinstance(prompt, str) else prompt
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
        payload = {'tool_name': 'Agent', 'tool_input': {'subagent_type': 'orion:software-engineer', 'prompt': prompt + LINES}}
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
               'tool_input': {'subagent_type': 'software-engineer', 'prompt': f'Task: single, estimate: 9 files, 1 min, {REASON}' + LINES}}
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


# --- Brief gate (decision 2026-11-27: blocks) ---------------------------------------------------------------------------
SINGLE = f'Task: single, estimate: 3 files, 10 min, {REASON}\n'
RL = 'Risk: Medium (trigger: test)\nTests: '
TL = SINGLE + RL  # the text that follows is the Tests line
REVIEWERS = ['orion:architecture-reviewer', 'architecture-reviewer']
LOG = Path('.claude') / 'orion-brief-lint.jsonl'


def log_lines(tmp_path):
    path = tmp_path / LOG
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []


def denied(result, *needles):
    rc, out, err = result
    assert rc == 2 and out == '' and err.startswith('brief_gate: launch of ')
    for n in needles:
        assert n in err, n
    assert 'orion:risk-levels' in err and 'Which tests to run' in err
    return err


# Risk and Tests lines -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize('agent,task', [('orion:software-engineer', SINGLE), ('software-engineer', 'Task: 1 of 2\n'),
                                        *[(a, '') for a in REVIEWERS]])
def test_missing_risk_and_tests_lines_are_denied_per_agent(run, tmp_path, agent, task):
    err = denied(run(task + 'do the work', tmp_path, agent=agent, lines=False), 'Risk: <High|Medium|Low> (trigger: <why>)', 'Tests: <scope>')
    assert [(r['rule'], r['action'], r['phrase']) for r in log_lines(tmp_path)] == [('missing_risk', 'deny', ''), ('missing_tests', 'deny', '')]
    assert str(tmp_path) not in err and 'do the work' not in err


def test_only_the_missing_line_is_named(run, tmp_path):
    err = denied(run('Task: 1 of 2\nRisk: High (trigger: deletes data)', tmp_path, lines=False), 'Tests: <scope>')
    assert 'Risk: <High' not in err
    err = denied(run('Task: 1 of 2\nTests: area', tmp_path, lines=False), 'Risk: <High')
    assert 'Tests: <scope>' not in err


@pytest.mark.parametrize('risk', ['Risk: High (trigger: secrets)', 'risk: medium (trigger: new behaviour)', '  RISK: LOW (trigger: docs only)',
                                  'Risk: Medium, trigger: new hook'])
def test_accepted_risk_forms(run, tmp_path, risk):
    assert run(f'Task: 1 of 1\n{risk}\ntests: touched area', tmp_path, lines=False) == (0, '', '')


@pytest.mark.parametrize('risk', ['Risk: Medium', 'Risk: Medium (trigger: )', 'Risk: Severe (trigger: x)', 'Risk (trigger: x)',
                                  'The Risk: Medium (trigger: x)', 'Risk:\nMedium (trigger: x)'])
def test_rejected_risk_forms(run, tmp_path, risk):
    denied(run(f'Task: 1 of 1\n{risk}\nTests: area', tmp_path, lines=False), 'Risk: <High')


@pytest.mark.parametrize('tests', ['Tests:', 'Tests:   ', 'Test: area', 'Tests - area', 'Our Tests: area', 'Tests-override: x'])
def test_rejected_tests_forms(run, tmp_path, tests):
    denied(run(f'Task: 1 of 1\nRisk: Low (trigger: docs)\n{tests}', tmp_path, lines=False), 'Tests: <scope>')


def test_reviewer_needs_risk_and_tests_but_no_task_line(run, tmp_path):
    for agent in REVIEWERS:
        assert run('Review the diff.\nRisk: Medium (trigger: new behaviour)\nTests: fast tests and my attacks', tmp_path, agent=agent, lines=False) == (0, '', '')


def test_software_engineer_still_needs_the_task_line_first(run, tmp_path):
    rc, out, err = run('no task line', tmp_path)
    assert rc == 2 and err.count('Task: N of M') == 1 and 'brief_gate' not in err and log_lines(tmp_path) == []
    rc, out, err = run('no task line', tmp_path, lines=False)
    assert rc == 2 and 'Task: N of M' in err and log_lines(tmp_path) == []


def allowed(result):
    """The launch passes silently; a denial shows the whole stderr (the matched phrase) in the failure message."""
    rc, out, err = result
    assert rc == 0, err
    assert (out, err) == ('', '')


# Content rules ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize('text,phrase', [
    ('Run the full suite before you finish.', 'full suite'),
    ('Then run the whole suite once.', 'whole suite'),
    ('Make sure the entire suite is green.', 'entire suite'),
    ('Run every test in the repo.', 'every test in the repo'),
    ('Run all tests in the project.', 'all tests in the project'),
    ('Run the entire test-suite.', 'entire test-suite'),
    ('Run the suite in full.', 'suite in full'),
    ('Run the whole tests folder.', 'whole tests folder'),
    ('Verify with `pytest` when done.', 'pytest'),
    ('Verify with `pytest .`', 'pytest .'),
    ('Verify with python -m pytest tests/ -q', 'pytest tests/'),
    ('Verify with python -m pytest -q', 'pytest -q'),
    ('pytest tests -x', 'pytest tests'),
    ('Run dotnet test at the end', 'dotnet test'),
    ('Run dotnet test App.sln', 'dotnet test App.sln'),
    ('Run npx vitest run', 'vitest run'),
    ('Run npm test', 'npm test'),
    ('Run npm t', 'npm t'),
    ('Run npx jest', 'jest'),
    ('Run tox', 'tox'),
    ('Run go test ./... .', 'go test ./...'),
])
@pytest.mark.parametrize('agent', ['orion:software-engineer', 'orion:architecture-reviewer'])
def test_full_suite_rule_denies(run, tmp_path, agent, text, phrase):
    prefix = TL if 'software' in agent else RL
    err = denied(run(prefix + text, tmp_path, agent=agent), f'says "{phrase}', 'the orchestrator runs the full suite', 'Tests-override: <reason')
    assert 'Risk: <High' not in err and 'the Tests line says' in err
    assert [(r['rule'], r['action'], r['phrase']) for r in log_lines(tmp_path)] == [('full_suite', 'deny', phrase)]


@pytest.mark.parametrize('text', [
    'Run pytest -k split_gate',
    'Run pytest plugins/orion/hooks/tests/test_split_task_gate.py -x',
    'Run pytest tests/hooks/test_a.py::test_one',
    'Run dotnet test --filter Name~Foo',
    'Run dotnet test App.Tests.csproj',
    'Run vitest src/a.test.ts',
    'Run pytest tests/unit/',
    'Run pytest --lf',
])
def test_filtered_or_targeted_commands_pass(run, tmp_path, text):
    assert run(TL + text, tmp_path) == (0, '', '')


@pytest.mark.parametrize('text', [
    'Never run the full suite.',
    'Do not run the whole suite; the orchestrator does.',
    "Don't run all tests, only the touched area.",
    'You must not run the entire suite.',
    'No full suite from you.',
    'The orchestrator runs the full suite once per batch.',
    'Run only your tests, not pytest on the whole folder.',
    'Do not hand-make mutants; use orion-mutate.',
    'Never write mutants by hand.',
    'Avoid manual mutants.',
])
def test_negated_wording_passes(run, tmp_path, text):
    assert run(TL + text, tmp_path) == (0, '', '')
    assert log_lines(tmp_path) == []


def test_negation_in_an_earlier_sentence_does_not_cover_a_later_one(run, tmp_path):
    denied(run(TL + 'Never skip red-green. Run the full suite after.', tmp_path), 'says "full suite')


def test_negation_window_is_six_words(run, tmp_path):
    assert run(TL + 'Never run it all and the full suite', tmp_path) == (0, '', '')
    denied(run(TL + 'Never run it all and then the full suite', tmp_path), 'says "full suite')


def test_negation_at_the_very_start_of_the_brief(run, tmp_path):
    assert run('Never run the full suite', tmp_path, agent='orion:architecture-reviewer') == (0, '', '')


@pytest.mark.parametrize('text', ['Make the mutants by hand.', 'Write manual mutants for the new lines.', 'Hand-made mutants are fine.',
                                  'Hand-make some mutants.', 'Check the mutations manually.'])
def test_manual_mutants_rule_denies(run, tmp_path, text):
    denied(run(TL + text, tmp_path), 'orion-mutate')
    assert [(r['rule'], r['action']) for r in log_lines(tmp_path)] == [('manual_mutants', 'deny')]


def test_heavy_tests_from_config(run, tmp_path):
    config(tmp_path, {'heavy_tests': ['tests/slow/test_render.py', 'test_big_scan']})
    denied(run(TL + 'Also run tests/slow/test_render.py to be sure.', tmp_path), '"tests/slow/test_render.py"', 'heavy_tests')
    denied(run(TL + 'Run TEST_BIG_SCAN now.', tmp_path), 'TEST_BIG_SCAN')
    assert [r['rule'] for r in log_lines(tmp_path)] == ['heavy_test', 'heavy_test']
    assert run(TL + 'Do not run tests/slow/test_render.py.', tmp_path) == (0, '', '')
    assert run(TL + 'Run tests/fast/test_a.py', tmp_path) == (0, '', '')


def test_heavy_tests_absent_or_malformed_is_ignored(run, tmp_path):
    assert run(TL + 'Run test_big_scan', tmp_path) == (0, '', '')
    for data in ({'heavy_tests': 'test_big_scan'}, {'heavy_tests': [1, None, '', '  ']}, {'heavy_tests': {'a': 1}}):
        config(tmp_path, data)
        assert run(TL + 'Run test_big_scan', tmp_path) == (0, '', '')


def test_valid_heavy_entries_survive_invalid_ones(run, tmp_path):
    config(tmp_path, {'heavy_tests': [1, None, '', 'test_big_scan']})
    denied(run(TL + 'Run test_big_scan', tmp_path), 'test_big_scan')


def test_blank_heavy_entries_match_nothing(run, tmp_path):
    config(tmp_path, {'heavy_tests': ['', '   ']})
    assert run(TL + 'Run the touched tests', tmp_path) == (0, '', '')


@pytest.mark.parametrize('data', ['{broken', '[1, 2]', '"text"', ''])
def test_malformed_config_does_not_break_the_gate(run, tmp_path, data):
    config(tmp_path, data)
    assert run(TL + 'fine', tmp_path) == (0, '', '')
    assert run('no task line', tmp_path)[0] == 2
    denied(run(TL + 'Run the full suite', tmp_path), 'says "full suite')


def test_all_problems_in_one_message(run, tmp_path):
    err = denied(run(SINGLE + 'Tests: Run the full suite and make mutants by hand.', tmp_path, lines=False),
                 'Risk: <High', 'says "full suite', 'by hand')
    assert [r['rule'] for r in log_lines(tmp_path)] == ['missing_risk', 'full_suite', 'manual_mutants']


@pytest.mark.parametrize('agent', ['orion:researcher', 'orion:qa-engineer', 'general-purpose', None])
def test_other_agent_types_are_never_touched(run, tmp_path, agent):
    assert run('Run the full suite and hand-made mutants', tmp_path, agent=agent, lines=False) == (0, '', '')
    assert log_lines(tmp_path) == []


# Override -----------------------------------------------------------------------------------------------------------------
def test_override_allows_a_heavy_run_logs_it_and_reminds(run, tmp_path):
    text = TL + 'Run the full suite once.\nTests-override: the migration touches every module, user asked for it\n'
    rc, out, err = run(text, tmp_path)
    w = warning(out)
    assert rc == 0 and err == '' and 'Tests-override accepted' in w and 'belong to the orchestrator' in w and w.count('\n') == 0
    assert [(r['rule'], r['action'], r['phrase']) for r in log_lines(tmp_path)] == [('override', 'override', 'full_suite: full suite')]


def test_override_reason_must_be_real(run, tmp_path):
    for line in ('Tests-override:', 'Tests-override: ok', 'Tests-override:   short   ', 'tests-override: 123456789'):
        denied(run(TL + 'Run the full suite.\n' + line, tmp_path), 'says "full suite')
    assert run(TL + 'Run the full suite.\ntests-override: 1234567890', tmp_path)[0] == 0
    assert run(TL + 'Run the full suite.\n  Tests-override: because the user said so', tmp_path)[0] == 0


def test_override_in_the_middle_of_a_line_does_not_count(run, tmp_path):
    denied(run(TL + 'Run the full suite. See Tests-override: because the user said so', tmp_path), 'says "full suite')


def test_override_does_not_replace_the_risk_and_tests_lines(run, tmp_path):
    err = denied(run(SINGLE + 'Run the full suite.\nTests-override: because the user said so', tmp_path, lines=False), 'Risk: <High', 'Tests: <scope>')
    assert 'says "' not in err and 'Tests-override: <reason' not in err
    assert [(r['rule'], r['action']) for r in log_lines(tmp_path)] == [('missing_risk', 'deny'), ('missing_tests', 'deny')]


def test_override_without_a_hit_is_silent_and_unlogged(run, tmp_path):
    assert run(TL + 'Tests-override: because the user said so', tmp_path) == (0, '', '')
    assert log_lines(tmp_path) == []


def test_override_covers_every_content_rule_and_the_reviewer(run, tmp_path):
    config(tmp_path, {'heavy_tests': ['test_big_scan']})
    text = RL + 'Run the full suite, test_big_scan and mutants by hand.\nTests-override: release check requested by the user'
    rc, out, _ = run(text, tmp_path, agent='orion:architecture-reviewer')
    assert rc == 0 and 'architecture-reviewer' in warning(out)
    assert [(r['rule'], r['action']) for r in log_lines(tmp_path)] == [('override', 'override')] * 3
    assert {r['agent'] for r in log_lines(tmp_path)} == {'architecture-reviewer'}


def test_override_joins_the_size_warning_in_one_output(run, tmp_path):
    rc, out, _ = run(f'Task: single, estimate: 9 files, 5 min, {REASON}\n' + RL + 'Run the full suite.\nTests-override: because the user said so', tmp_path)
    w = warning(out)
    assert rc == 0 and '9 files (budget 5)' in w and 'Tests-override accepted' in w and out.count('\n') == 1


# Size warning, log and fail-open -------------------------------------------------------------------------------------------
def test_size_warning_stays_a_warning(run, tmp_path):
    rc, out, err = run(f'Task: single, estimate: 9 files, 5 min, {REASON}', tmp_path)
    assert rc == 0 and err == '' and '9 files (budget 5)' in warning(out)


def test_denied_launch_prints_nothing_on_stdout_and_task_block_is_not_logged(run, tmp_path):
    rc, out, err = run('Run the full suite, no task line', tmp_path)
    assert rc == 2 and out == '' and 'Task: N of M' in err and log_lines(tmp_path) == []


def test_log_has_only_date_agent_rule_phrase_action(run, tmp_path):
    secret = 'SECRET-TOKEN-123 ' * 20
    run(TL + secret + 'then run the full suite ' + secret, tmp_path)
    run(TL + 'Run pytest --token=SECRET-9 -x', tmp_path)
    lines = log_lines(tmp_path)
    assert len(lines) == 2
    for r in lines:
        assert set(r) == {'date', 'agent', 'rule', 'phrase', 'action'} and len(r['phrase']) <= 80 and r['agent'] == 'software-engineer'
        assert r['action'] == 'deny' and 'SECRET' not in json.dumps(r) and len(r['date']) == 10
    assert lines[0]['phrase'] == 'full suite' and lines[1]['phrase'] == 'pytest --token'


def test_override_phrase_is_cut_to_80_characters(run, tmp_path):
    config(tmp_path, {'heavy_tests': ['x' * 200]})
    run(TL + 'Run ' + 'x' * 200 + '\nTests-override: because the user said so', tmp_path)
    (r,) = log_lines(tmp_path)
    assert r['rule'] == 'override' and len(r['phrase']) == 80


def test_log_appends_and_unwritable_log_fails_open(run, tmp_path):
    run(TL + 'Run the full suite', tmp_path)
    run(TL + 'Run the full suite', tmp_path)
    assert len(log_lines(tmp_path)) == 2
    blocked = tmp_path / 'other'
    blocked.mkdir()
    (blocked / '.claude').write_text('a file where the folder should be', encoding='utf-8')
    denied(run(TL + 'Run the full suite', blocked), 'says "full suite')


def test_clean_brief_creates_no_log_file(run, tmp_path):
    assert run(TL + 'Run the touched tests', tmp_path) == (0, '', '')
    assert not (tmp_path / '.claude').exists()


def test_brief_gate_error_fails_open_and_keeps_the_size_warning(run, tmp_path, monkeypatch):
    monkeypatch.setattr(split_task_gate, 'lint_brief', lambda *a: 1 / 0)
    rc, out, err = run(f'Task: single, estimate: 9 files, 5 min, {REASON}\nRun the full suite.', tmp_path)
    assert rc == 0 and '9 files (budget 5)' in warning(out) and 'brief_gate' not in out
    assert run('Task: 1 of 2\nRun the full suite', tmp_path) == (0, '', '')
    assert run('no task line', tmp_path)[0] == 2


def test_real_process_denies_with_exit_2_and_stderr(tmp_path):
    def cli(agent, prompt):
        payload = {'tool_name': 'Agent', 'tool_input': {'subagent_type': agent, 'prompt': prompt}}
        r = subprocess.run([sys.executable, '-I', str(GATE)], input=json.dumps(payload), capture_output=True, text=True, timeout=30,
                           env={**os.environ, 'CLAUDE_PROJECT_DIR': str(tmp_path)})
        return r.returncode, r.stdout, r.stderr
    rc, out, err = cli('orion:architecture-reviewer', 'Run the full suite.')
    assert rc == 2 and out == '' and 'Risk: <High' in err and 'Tests: <scope>' in err and 'says' not in err
    rc, out, err = cli('orion:architecture-reviewer', RL + 'Run the full suite.')
    assert rc == 2 and out == '' and 'Risk: <High' not in err and 'says "full suite' in err
    assert cli('orion:architecture-reviewer', 'Review it.' + LINES) == (0, '', '')
    rc, out, err = cli('orion:architecture-reviewer', RL + 'Run the full suite.\nTests-override: user asked for it')
    assert rc == 0 and err == '' and 'Tests-override accepted' in warning(out)
    assert cli('orion:researcher', 'Run the full suite.') == (0, '', '')
    assert [r['action'] for r in log_lines(tmp_path)] == ['deny', 'deny', 'deny', 'override']


# Review round 1: only the Tests line is linted; area commands; list/bold keys; risk word ---------------------------------------
@pytest.mark.parametrize('text', [
    'Do not run the full suite; the orchestrator runs it once per batch.',
    'Context: the whole suite was red on main yesterday because of a flaky test.',
    'Finding F2: the last worker ran the full suite for 45 minutes and wrote mutants by hand. Run pytest . at the end.',
    'The previous report says the whole suite took 31 min; use `pytest tests/hooks` instead.',
    'Skip test_full_render: it is heavy and the orchestrator runs it.',
    'Run all the tests of the touched area (hooks/tests/test_x.py).',
    'npm test and dotnet test were the old commands.',
])
def test_text_outside_the_tests_line_is_never_linted(run, tmp_path, text):
    """F1: a mention in findings, context or a quote is not a request; only the Tests line counts."""
    config(tmp_path, {'heavy_tests': ['test_full_render']})
    for agent in ('orion:software-engineer', 'orion:architecture-reviewer'):
        allowed(run(SINGLE + 'Risk: Medium (trigger: t)\nTests: tests/hooks -x\n' + text, tmp_path, agent=agent, lines=False))
        allowed(run(text + '\n' + SINGLE + 'Risk: Medium (trigger: t)\nTests: tests/hooks -x', tmp_path, agent=agent, lines=False))
    assert log_lines(tmp_path) == []


def test_override_reason_text_is_not_linted(run, tmp_path):
    allowed(run(TL + 'tests/x.py\nTests-override: the full suite is not needed here, just words', tmp_path))


def test_tests_line_continuation_is_linted_and_the_next_paragraph_is_not(run, tmp_path):
    denied(run(SINGLE + 'Risk: Low (trigger: t)\nTests: tests/x.py -x\n  then the full suite\n', tmp_path, lines=False), 'says "full suite')
    denied(run(SINGLE + 'Risk: Low (trigger: t)\nTests: tests/x.py -x\n\tpytest .\n', tmp_path, lines=False), 'says "pytest .')
    allowed(run(SINGLE + 'Risk: Low (trigger: t)\nTests: tests/x.py -x\n\nRun the full suite.\n', tmp_path, lines=False))
    allowed(run(SINGLE + 'Risk: Low (trigger: t)\nTests: tests/x.py -x\nRun the full suite.\n', tmp_path, lines=False))


@pytest.mark.parametrize('text', [
    'pytest tests/hooks -x (the touched area)',
    'pytest hooks -x',
    'pytest hooks/tests -q',
    'npm test -- --run src/parser',
    'pytest -n auto tests/hooks',
    'pytest -p no:cacheprovider hooks',
    'python -m pytest plugins/orion/hooks/tests/test_split_task_gate.py -x',
    'pytest -x test_one.py',
    'dotnet test --filter Name~Foo',
    'dotnet test App.Tests.csproj',
    'vitest run src/a.test.ts',
    'jest src/parser',
    'go test ./pkg/parser',
    'pytest tests/hooks and then report',
])
def test_area_commands_are_targets_not_full_runs(run, tmp_path, text):
    """F2: any positional other than `.` or a top-level tests folder names an area."""
    allowed(run(TL + text, tmp_path))


@pytest.mark.parametrize('text,phrase', [
    ('pytest -x', 'pytest -x'),
    ('pytest -n auto', 'pytest -n'),
    ('pytest ./tests/ -q', 'pytest ./tests/'),
    ('pytest tests, then report', 'pytest tests'),
    ('Run pytest and report', 'pytest'),
    ('npm test -- --run', 'npm test --'),
])
def test_bare_or_top_level_commands_are_full_runs(run, tmp_path, text, phrase):
    denied(run(TL + text, tmp_path), f'says "{phrase}')


@pytest.mark.parametrize('text', ['Report when all tests of the area pass.', 'all tests in tests/test_parser.py, with -x',
                                  'all the tests of hooks/tests/test_x.py', 'Check that all tests pass.', 'every test of the parser'])
def test_scoped_or_bare_all_tests_is_not_a_full_suite(run, tmp_path, text):
    """F3: bare "all tests" is dropped; only all/every test in the repo, project, solution or codebase counts."""
    allowed(run(TL + text, tmp_path))


@pytest.mark.parametrize('text', [
    'tests/test_layout.py -x (test_full_render stays with the orchestrator)',
    'tests/test_layout.py; test_full_render is left for the orchestrator',
    'tests/test_layout.py, skip test_full_render',
    'tests/test_layout.py, leave test_full_render out',
    'pytest tests/hooks -k "not test_full_render"',
    'exclude test_full_render, the orchestrator keeps it',
    'tests/test_layout.py (the orchestrator runs test_full_render)',
])
def test_heavy_test_named_only_to_leave_it_out_is_allowed(run, tmp_path, text):
    config(tmp_path, {'heavy_tests': ['test_full_render']})
    allowed(run(TL + text, tmp_path))


@pytest.mark.parametrize('text', ['No excuses, run the full suite.', 'As the orchestrator asked, run the full suite.',
                                  'Not only fix it: run the full suite'])
def test_negation_word_check_is_local_and_the_bare_word_orchestrator_does_not_excuse(run, tmp_path, text):
    if text.startswith('No excuses'):
        allowed(run(TL + text, tmp_path))  # known gap of a lint: "No" within six words excuses it (README)
    else:
        denied(run(TL + text, tmp_path), 'says "full suite')


@pytest.mark.parametrize('keys', [
    '- **Risk:** Medium (trigger: parser)\n- **Tests:** tests/test_parser.py -x',
    '* Risk: Medium (trigger: parser)\n* Tests: area',
    '**Risk**: Low (trigger: docs)\n__Tests__: area',
    'Risk : High (trigger: secrets)\nTests : area',
    '  - risk: medium, trigger: parser\n  - tests: area',
])
def test_markdown_list_bold_and_spaced_keys_are_accepted(run, tmp_path, keys):
    allowed(run('Task: 1 of 1\n' + keys, tmp_path, lines=False))


def test_bold_tests_line_is_still_linted(run, tmp_path):
    denied(run('Task: 1 of 1\nRisk: Low (trigger: x)\n- **Tests:** run the full suite', tmp_path, lines=False), 'says "full suite')


@pytest.mark.parametrize('risk', ['Risk: Medium-High (trigger: x)', 'Risk: Mediumish (trigger: x)', 'Risk: Low_ish (trigger: x)'])
def test_risk_level_word_must_end_at_a_space_paren_comma_or_line_end(run, tmp_path, risk):
    denied(run(f'Task: 1 of 1\n{risk}\nTests: area', tmp_path, lines=False), 'Risk: <High')


@pytest.mark.parametrize('risk', ['Risk: Medium (trigger: x)', 'Risk: Medium, trigger: x', 'Risk: Medium\ttrigger: x'])
def test_risk_level_word_accepted_endings(run, tmp_path, risk):
    allowed(run(f'Task: 1 of 1\n{risk}\nTests: area', tmp_path, lines=False))


def test_log_phrase_keeps_only_the_keyword_and_the_first_argument(run, tmp_path):
    """F8: no `=value` and no later arguments of a command reach the log."""
    run(TL + 'pytest --api-key=SECRET-1 --other=SECRET-2', tmp_path)
    run(TL + 'pytest -x --token=SECRET-4', tmp_path)
    for r in log_lines(tmp_path):
        assert 'SECRET' not in json.dumps(r)
    assert [r['phrase'] for r in log_lines(tmp_path)] == ['pytest --api-key', 'pytest -x']


def test_orchestrator_note_after_the_phrase_counts_only_within_eight_words(run, tmp_path):
    config(tmp_path, {'heavy_tests': ['test_full_render']})
    allowed(run(TL + 'test_full_render one two three four five left for orchestrator', tmp_path))
    denied(run(TL + 'test_full_render one two three four five six seven left for orchestrator', tmp_path), 'says "test_full_render')
    # A bare "for" is not a hand-off (reviewer r1 M1): this asks the worker to run it.
    denied(run(TL + 'run test_full_render for the orchestrator', tmp_path), 'says "test_full_render')


# The brief-lint log is written only where it really is (audit finding, Codex P3) -------------------------------------------
DENY_PROMPT = TL + 'Run the full suite.\n'


def _make_link(link, target):
    try:
        os.symlink(target, link, target_is_directory=Path(target).is_dir())
    except (OSError, NotImplementedError):
        if os.name != 'nt' or not Path(target).is_dir():
            pytest.skip('cannot create symlinks here')
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)], check=True, capture_output=True)


def test_normal_lint_log_is_still_written(run, tmp_path):
    denied(run(DENY_PROMPT, tmp_path), 'says "full suite')
    assert [r['rule'] for r in log_lines(tmp_path)] == ['full_suite']


def test_lint_log_not_written_through_a_linked_parent(run, tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    project = tmp_path / 'project'
    project.mkdir()
    _make_link(project / '.claude', outside)
    denied(run(DENY_PROMPT, project), 'says "full suite')  # the gate decision is unchanged
    assert list(outside.iterdir()) == []


def test_lint_log_not_written_through_a_linked_parent_that_stays_inside_the_project(run, tmp_path):
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    _make_link(tmp_path / '.claude', elsewhere)
    denied(run(DENY_PROMPT, tmp_path), 'says "full suite')
    assert list(elsewhere.iterdir()) == []


def test_lint_log_not_written_through_a_symlinked_file(run, tmp_path):
    project = tmp_path / 'project'
    (project / '.claude').mkdir(parents=True)
    victim = tmp_path / 'victim.txt'
    victim.write_bytes(b'precious')
    try:
        os.symlink(victim, project / LOG)
    except (OSError, NotImplementedError):
        pytest.skip('cannot create symlinks here')
    denied(run(DENY_PROMPT, project), 'says "full suite')
    assert victim.read_bytes() == b'precious'


def test_lint_log_not_written_to_a_symlink_that_stays_inside_the_project(run, tmp_path):
    (tmp_path / '.claude').mkdir()
    other = tmp_path / 'notes.txt'
    other.write_bytes(b'precious')
    try:
        os.symlink(other, tmp_path / LOG)
    except (OSError, NotImplementedError):
        pytest.skip('cannot create symlinks here')
    denied(run(DENY_PROMPT, tmp_path), 'says "full suite')
    assert other.read_bytes() == b'precious'


def test_lint_log_not_written_to_a_hardlinked_file(run, tmp_path):
    (tmp_path / '.claude').mkdir()
    victim = tmp_path / 'victim.txt'
    victim.write_bytes(b'precious')
    os.link(victim, tmp_path / LOG)
    denied(run(DENY_PROMPT, tmp_path), 'says "full suite')
    assert victim.read_bytes() == b'precious'


@pytest.mark.parametrize('line', [
    f'Task: single, estimate: 2 files (a.py + its test), 15 min, {REASON}',
    f'Task: single, estimate: 15 min (incl. tests), 2 files, {REASON}',
    f'Task: single, estimate: 2 files (a.py + its test), 15 min (padded), {REASON}',
    f'Task: single, estimate: 2 files(x), 15 min(y), {REASON}'])
def test_short_parenthetical_note_after_either_value_is_accepted(run, tmp_path, line):
    assert run(line, tmp_path) == (0, '', '')


def test_note_does_not_hide_an_over_budget_value(run, tmp_path):
    rc, out, _ = run(f'Task: single, estimate: 2 files (a.py), 40 min (long), {REASON}', tmp_path)
    assert rc == 0 and '40 min (budget 15)' in warning(out)


@pytest.mark.parametrize('line', [
    f'Task: single, estimate: 2 files (x, 99 min), {REASON}',
    f'Task: single, estimate: 2 files (x), 3 files (y, 5 min), {REASON}',
    f'Task: single, estimate: 2 files (a) b), 15 min, {REASON}',
    f'Task: single, estimate: 2 files (a, b), 15 min, {REASON}',
    f'Task: single, estimate: 2 files ({"x" * 80}), 15 min, {REASON}'])
def test_note_with_comma_close_paren_or_too_long_never_makes_a_line_valid(run, tmp_path, line):
    assert 'without an estimate' in warning(run(line, tmp_path)[1])


def test_estimate_note_never_spans_a_line_break():
    import split_task_gate as g
    assert g.estimate('estimate: 2 files (a\nb), 15 min') is None
    assert g.estimate('estimate: 2 files (a\r\nb), 15 min') is None
