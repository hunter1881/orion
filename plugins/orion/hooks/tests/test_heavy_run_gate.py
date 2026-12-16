"""Tests for hooks/heavy_run_gate.py: every case runs the hook as a subprocess, as Claude Code starts it (python -I)."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1]
GATE = HOOKS / 'heavy_run_gate.py'
LOCK = 'lock'
WORKER = 'worker'
PASS = 'pass'


def run_hook(payload, project=None, raw=None):
    """(exit code, stdout, stderr) of the hook for a payload dict (or a raw stdin string)."""
    env = {**os.environ}
    env.pop('CLAUDE_PROJECT_DIR', None)
    if project is not None:
        env['CLAUDE_PROJECT_DIR'] = str(project)
    r = subprocess.run([sys.executable, '-I', str(GATE)], input=raw if raw is not None else json.dumps(payload),
                       capture_output=True, text=True, env=env, timeout=30)
    return r.returncode, r.stdout, r.stderr


def call(command, tool='Bash', agent=None, project=None):
    payload = {'tool_name': tool, 'tool_input': {'command': command}, 'cwd': str(project or '.')}
    if agent:
        payload['agent_type'] = agent
    return run_hook(payload, project)


def verdict(command, tool='Bash', agent=None, project=None):
    """PASS, LOCK (denied: use orion-run) or WORKER (denied: the orchestrator runs it); asserts the output contract."""
    rc, out, err = call(command, tool, agent, project)
    assert rc == 0 and err == ''
    if not out.strip():
        return PASS
    d = json.loads(out)
    assert set(d) == {'hookSpecificOutput'}
    h = d['hookSpecificOutput']
    assert h['hookEventName'] == 'PreToolUse'
    if 'additionalContext' in h:
        return PASS
    assert h['permissionDecision'] == 'deny'
    reason = h['permissionDecisionReason']
    return WORKER if 'orchestrator' in reason else LOCK


def reason_of(command, **kw):
    return json.loads(call(command, **kw)[1])['hookSpecificOutput']['permissionDecisionReason']


def config(tmp_path, data):
    (tmp_path / '.claude').mkdir(exist_ok=True)
    (tmp_path / '.claude' / 'orion.json').write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')
    return tmp_path


# G1: launches that must be denied, outside orion-run
LAUNCHES = [
    'pytest',
    'pytest -x tests/test_a.py',
    'python -m pytest tests/',
    'python3 -I -m pytest',
    'py -m pytest',
    'uv run pytest -x',
    'uv run --with pytest-cov pytest',
    'poetry run pytest',
    'FOO=1 BAR=2 pytest',
    'time pytest',
    'cd src && pytest',
    'cd src; pytest',
    'echo start | pytest',
    'make build || pytest',
    'cd x &&\n  pytest',
    './.venv/bin/pytest',
    'C:\\proj\\.venv\\Scripts\\pytest.exe tests',
    '& pytest',
    '& "C:\\proj\\.venv\\Scripts\\pytest.exe" tests',
    'dotnet test',
    'dotnet test src/App.Tests/App.Tests.csproj',
    'vitest',
    'vitest run',
    'npx vitest run',
    'pnpm exec vitest',
    'jest --ci',
    'npm test',
    'npm run test:unit',
    'npm t',
    'pnpm test',
    'pnpm run test',
    'yarn test',
    'yarn test:e2e',
    'ng test',
    'npx ng test --watch=false',
    'karma start',
    'playwright test',
    'npx playwright test --project=chromium',
    'npx stryker run',
    'dotnet stryker',
    'dotnet-stryker --project x.csproj',
    '(cd web && npm test)',
    'if true; then pytest; fi',
    'timeout 600 pytest',
    'nice -n 5 pytest',
    'pytest > out.txt 2>&1',
    'uvx pytest',
    'Start-Process pytest',
]

# G2: mentions and information-only calls pass
MENTIONS = [
    'grep -rn pytest tests/',
    'rg "dotnet test" docs',
    'cat tests/test_pytest_hooks.py',
    'echo "run pytest next"',
    'echo pytest; ls',
    'git commit -m "Run pytest and dotnet test in CI"',
    "git commit -m 'npm test is slow; vitest too'",
    'git commit -m "$(cat <<\'EOF\'\nfix: pytest wrapper\n\npytest\nEOF\n)"',
    'cat <<EOF\npytest\nEOF',
    '# pytest later\nls',
    'pytest --collect-only',
    'pytest --version',
    'pytest --help',
    'python -m pytest --co -q',
    'dotnet test --list-tests',
    'vitest --help',
    'pip install pytest',
    'python -m pip install pytest pytest-cov',
    'uv add pytest',
    'uv pip install pytest',
    'npm install --save-dev vitest',
    'ls .pytest_cache/ pytest.ini',
    'rm -rf .pytest_cache',
    'cd pytest-demo && ls',
    'python scripts/pytest_helper.py',
    'git log --oneline -- tests/test_pytest.py',
    'which pytest',
    'Get-Content pytest.ini',
    'Select-String -Path *.py -Pattern "pytest"',
    'Write-Host "dotnet test"',
    'python -c "import pytest"',
    'npm run build',
    'dotnet build',
    '',
]

# G3: orion-run forms pass untouched (including a single test file for a worker)
THROUGH_ORION_RUN = [
    'orion-run -- pytest',
    'orion-run -- pytest -x tests/test_a.py',
    'orion-run --label "full suite" --wait-max 90 -- pytest',
    'orion-run --label=x -- dotnet test',
    'orion-run.cmd -- npm test',
    'C:\\tools\\orion\\bin\\orion-run.cmd -- vitest run',
    '/opt/orion/bin/orion-run -- uv run pytest',
    '& "C:\\tools\\orion\\bin\\orion-run.cmd" -- pytest',
    'cd x && orion-run -- pytest',
    'FOO=1 orion-run -- python -m pytest',
    'orion-run -- echo hello',
]


@pytest.mark.parametrize('command', LAUNCHES)
def test_launches_outside_orion_run_are_denied(command):
    result = verdict(command)
    assert result == LOCK
    assert verdict(command, tool='PowerShell') == LOCK


@pytest.mark.parametrize('command', MENTIONS)
def test_mentions_and_information_calls_pass(command):
    result = verdict(command)
    assert result == PASS
    assert verdict(command, tool='PowerShell') == PASS


@pytest.mark.parametrize('command', THROUGH_ORION_RUN)
def test_orion_run_forms_pass(command):
    result = verdict(command)
    assert result == PASS


def test_table_is_big_enough():
    assert len(LAUNCHES) + len(MENTIONS) + len(THROUGH_ORION_RUN) >= 40


def test_reason_gives_the_exact_replacement_for_the_launching_segment():
    reason = reason_of('cd src && FOO=1 uv run pytest -x tests/a.py && echo done')
    assert 'Run instead: cd src && FOO=1 orion-run -- uv run pytest -x tests/a.py && echo done . ' in reason
    assert 'low priority' in reason and 'turn' in reason and 'in the background' in reason
    assert reason.count('\n') == 0 and len(reason) < 400


def test_only_the_launching_segment_decides():
    assert verdict('orion-run -- pytest && pytest') == LOCK
    assert verdict('pytest --collect-only && echo pytest') == PASS


# G4: a software-engineer asking for a full suite
WORKER_CASES = [
    ('orion:software-engineer', 'orion-run -- pytest', WORKER),
    ('software-engineer', 'orion-run -- pytest', WORKER),
    ('orion:software-engineer', 'orion-run -- pytest -n auto', WORKER),
    ('orion:software-engineer', 'orion-run -- pytest .', WORKER),
    ('orion:software-engineer', 'orion-run -- pytest tests', WORKER),
    ('orion:software-engineer', 'orion-run -- dotnet test', WORKER),
    ('orion:software-engineer', 'orion-run -- npm test', WORKER),
    ('orion:software-engineer', 'orion-run -- vitest run', WORKER),
    ('orion:software-engineer', 'orion-run -- pytest tests/slow/test_render.py', WORKER),  # heavy_tests fragment
    ('orion:software-engineer', 'pytest', WORKER),
    ('orion:software-engineer', 'orion-run -- pytest tests/hooks -x', PASS),
    ('orion:software-engineer', 'orion-run -- pytest tests/test_a.py -k "case" -x', PASS),
    ('orion:software-engineer', 'orion-run -- pytest -k case', PASS),
    ('orion:software-engineer', 'orion-run -- dotnet test src/App.Tests/App.Tests.csproj', PASS),
    ('orion:software-engineer', 'pytest tests/test_a.py', LOCK),
    ('orion:software-engineer', 'orion-run -- render-all --everything', WORKER),  # heavy_commands
    ('orion:architecture-reviewer', 'orion-run -- pytest', PASS),
    ('orion:researcher', 'orion-run -- pytest', PASS),
    (None, 'orion-run -- pytest', PASS),
    ('', 'orion-run -- pytest', PASS),
]


@pytest.mark.parametrize('agent,command,expected', WORKER_CASES)
def test_worker_full_suite_is_denied_even_through_orion_run(tmp_path, agent, command, expected):
    project = config(tmp_path, {'heavy_tests': ['tests/slow'], 'heavy_commands': [r'render-all\b']})
    result = verdict(command, agent=agent, project=project)
    assert result == expected


@pytest.mark.parametrize('command', [
    'orion-run -- dotnet test -f net8.0',
    'orion-run -- dotnet test --framework net8.0',
    'orion-run -- pytest --cov src',
    'orion-run -- pytest --cov-report term',
    'orion-run -- pytest -r a',
    'orion-run -- pytest --ignore tests/slow',
    'orion-run -- pytest --ignore-glob tests/slow/*',
    'orion-run -- pytest --deselect tests/a.py::t',
    'orion-run -- pytest --some-plugin-option value',  # the class: an unknown option whose value is not a target
    'orion-run -- python -m pytest -p xdist -o x=1 cache',
    'orion-run -- dotnet test --logger trx Release',
])
def test_worker_full_suite_with_an_option_value_first_is_denied(tmp_path, command):
    (tmp_path / 'src').mkdir()  # `--cov src`: an existing folder that is an option value is still not a target
    result = verdict(command, agent='orion:software-engineer', project=tmp_path)
    assert result == WORKER, 'WORKER FULL SUITE PASSED: %s' % command


@pytest.mark.parametrize('command,expected', [
    ('orion-run -- pytest tests/hooks', PASS),
    ('orion-run -- pytest tests\\hooks\\test_x.py', PASS),
    ('orion-run -- pytest test_gate.py', PASS),
    ('orion-run -- pytest "test_gate.py::test_x"', PASS),
    ('orion-run -- pytest unit_tests', PASS),
    ('orion-run -- dotnet test App.Tests', PASS),
    ('orion-run -- dotnet test App.Tests.csproj -f net8.0', PASS),
    ('orion-run -- npx vitest run gate', PASS),  # vitest, jest and playwright: a positional is a file filter
    ('orion-run -- jest gate', PASS),
    ('orion-run -- pytest mysuite', PASS),  # exists in cwd
    ('orion-run -- pytest missing', WORKER),  # neither a path nor an existing name
    ('orion-run -- dotnet test App.sln', WORKER),
    ('orion-run -- npx vitest run tests', WORKER),
])
def test_a_positional_counts_as_a_target_only_when_it_looks_like_one(tmp_path, command, expected):
    (tmp_path / 'mysuite').mkdir()
    assert verdict(command, agent='orion:software-engineer', project=tmp_path) == expected


@pytest.mark.parametrize('command,expected', [
    ('cd plugins/orion/hooks && python -m pytest tests/test_x.py',
     'cd plugins/orion/hooks && orion-run -- python -m pytest tests/test_x.py'),
    ('PYTHONPATH=src pytest tests/x.py', 'PYTHONPATH=src orion-run -- pytest tests/x.py'),
    ('pytest a.py 2>&1 | tail -5 && npm test', 'orion-run -- pytest a.py 2>&1 | tail -5 && orion-run -- npm test'),
    ('time -p pytest a.py', 'time -p orion-run -- pytest a.py'),
])
def test_reason_repeats_the_whole_command_with_orion_run_at_each_launch(command, expected):
    reason = reason_of(command)
    assert 'Run instead: %s . ' % expected in reason, 'CONTEXT DROPPED: %s' % reason


def test_reason_for_a_huge_command_stays_short():
    reason = reason_of('echo x && ' * 400 + 'pytest a.py')
    assert 'too long to repeat' in reason and 'pytest a.py' in reason and len(reason) < 700


@pytest.mark.parametrize('command,expected', [
    ('npm run testdata:generate', PASS),
    ('pnpm testdata', PASS),
    ('yarn run testing-tools', PASS),
    ('npm run test:e2e', LOCK),
    ('pnpm test:unit', LOCK),
    ('yarn workspace web test', LOCK),
    ('yarn workspace web build', PASS),
    ('yarn workspace', PASS),
    ('xargs pytest < files.txt', LOCK),
    ('xargs -n 1 -I {} pytest {}', LOCK),
    ('xargs grep pytest', PASS),
    ('npm exec -- vitest run', LOCK),
    ('npx -- vitest run', LOCK),
    ('time -p pytest tests', LOCK),
    ('time -f %e pytest tests', LOCK),
    ('time ls', PASS),
    ('pytest tests/x.py &', LOCK),
    ('pytest tests/x.py & ', LOCK),
    ('git commit -m "$(cat <<\'EOF\'\nA 12" monitor\npytest note\nEOF\n)"', PASS),
    ('git commit -m "$(cat <<EOF\nodd \' quote\nnpm test\nEOF\n)" && echo ok', PASS),
    ('git commit -m "$(cat <<EOF\nodd " quote\nEOF\n)" && pytest a.py', LOCK),
    ('echo "$(echo "(nested)")" && pytest', LOCK),
    ('echo "$(unclosed pytest', PASS),
])
def test_round_one_launch_and_mention_edges(command, expected):
    assert verdict(command) == expected, 'MISCLASSIFIED: %s' % command


@pytest.mark.parametrize('command,expected', [
    ('orion-run -- python -m pytest `\n  tests\\hooks\\test_x.py -x', PASS),
    ('orion-run -- python -m pytest `\r\n  tests\\hooks\\test_x.py -x', PASS),
    ('orion-run -- python -m pytest `\r  tests\\hooks\\test_x.py -x', PASS),
    ('orion-run -- python -m pytest `\n  -x', WORKER),
    ('orion-run -- pytest -k "a`"b" tests\\x.py', PASS),
])
def test_powershell_backtick_continues_a_line_for_workers(command, expected):
    assert verdict(command, tool='PowerShell', agent='orion:software-engineer') == expected


def test_powershell_backtick_escape_keeps_the_launch_visible():
    assert verdict('Write-Host `"x`" ; pytest', tool='PowerShell') == LOCK
    assert verdict('Write-Host "a`"; pytest"', tool='PowerShell') == PASS


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_backslash_line_continuation_keeps_the_target_for_workers(newline):
    command = 'orion-run -- python -m pytest \\%s  tests/hooks/test_x.py -x' % newline
    assert verdict(command, agent='orion:software-engineer') == PASS, 'CONTINUATION SPLIT THE SEGMENT'


def test_heavy_commands_given_as_a_string_gets_a_note(tmp_path):
    project = config(tmp_path, {'heavy_commands': 'make e2e'})
    rc, out, err = call('ls', project=project)
    assert rc == 0 and err == ''
    note = json.loads(out)['hookSpecificOutput']['additionalContext']
    assert 'must be a list' in note and '.claude/orion.json' in note


def test_worker_reason_says_the_orchestrator_runs_it():
    reason = reason_of('orion-run -- pytest', agent='orion:software-engineer')
    assert 'orchestrator' in reason and 'orion-run -- pytest' in reason


def test_worker_message_does_not_send_a_worker_in_circles():
    reason = reason_of('pytest', agent='orion:software-engineer')
    assert 'belongs to the orchestrator' in reason


# G5: configuration
def test_opt_out_turns_the_gate_off(tmp_path):
    project = config(tmp_path, {'heavy_run_gate': False, 'heavy_commands': ['render']})
    assert verdict('pytest', project=project) == PASS
    assert verdict('python render.py', project=project) == PASS
    assert verdict('orion-run -- pytest', agent='orion:software-engineer', project=project) == PASS


@pytest.mark.parametrize('value', [True, None, 0, 'false'])
def test_only_a_real_false_turns_it_off(tmp_path, value):
    project = config(tmp_path, {'heavy_run_gate': value})
    assert verdict('pytest', project=project) == LOCK


def test_heavy_commands_regex_is_denied_and_mentions_pass(tmp_path):
    project = config(tmp_path, {'heavy_commands': [r'render_all\.py', r'^npm run (render|e2e)']})
    assert verdict('python scripts/render_all.py --full', project=project) == LOCK
    assert verdict('FOO=1 uv run python scripts/render_all.py', project=project) == LOCK
    assert verdict('npm run e2e', project=project) == LOCK
    assert verdict('orion-run -- python scripts/render_all.py', project=project) == PASS
    assert verdict('echo render_all.py', project=project) == PASS
    assert verdict('grep render_all.py README.md', project=project) == PASS
    assert verdict('git commit -m "fix render_all.py"', project=project) == PASS
    assert verdict('python scripts/other.py', project=project) == PASS


def test_invalid_regex_is_skipped_with_a_note_and_valid_ones_still_work(tmp_path):
    project = config(tmp_path, {'heavy_commands': ['([unclosed', 'render_all']})
    rc, out, err = call('ls', project=project)
    assert rc == 0 and err == ''
    note = json.loads(out)['hookSpecificOutput']['additionalContext']
    assert 'entry 0' in note and 'skipped' in note and 'permissionDecision' not in out
    assert verdict('python render_all.py', project=project) == LOCK
    assert verdict('pytest', project=project) == LOCK


@pytest.mark.parametrize('commands', ['render', 5, [None, 3, ''], {'a': 1}])
def test_odd_heavy_commands_values_never_crash(tmp_path, commands):
    project = config(tmp_path, {'heavy_commands': commands})
    rc, _, err = call('ls', project=project)
    assert rc == 0 and err == ''
    assert verdict('pytest', project=project) == LOCK


@pytest.mark.parametrize('content', ['{not json', '[1, 2]', '"text"', ''])
def test_unreadable_config_keeps_the_default_behavior(tmp_path, content):
    project = config(tmp_path, content)
    assert verdict('pytest', project=project) == LOCK
    assert verdict('ls', project=project) == PASS


def test_config_comes_from_cwd_when_no_project_dir(tmp_path):
    config(tmp_path, {'heavy_run_gate': False})
    payload = {'tool_name': 'Bash', 'tool_input': {'command': 'pytest'}, 'cwd': str(tmp_path)}
    assert run_hook(payload) == (0, '', '')


# fail open
@pytest.mark.parametrize('raw', ['', '{', 'not json', '[]', '"x"', 'null', '{"tool_name": "Bash"}',
                                 '{"tool_name": "Bash", "tool_input": "pytest"}',
                                 '{"tool_name": "Bash", "tool_input": {"command": 5}}',
                                 '{"tool_name": "Bash", "tool_input": {"command": ["pytest"]}}',
                                 '{"tool_name": "Read", "tool_input": {"command": "pytest"}}',
                                 '{"tool_name": "Bash", "tool_input": {"command": "pytest"}, "cwd": 5, "agent_type": 7}'])
def test_malformed_input_never_blocks(raw):
    rc, out, err = run_hook(None, raw=raw)
    assert rc == 0 and err == ''
    assert 'deny' not in out or raw.endswith('"agent_type": 7}')  # a real launch with odd extra fields is still a launch


def test_odd_cwd_and_agent_fields_still_gate_the_launch():
    rc, out, _ = run_hook(None, raw='{"tool_name": "Bash", "tool_input": {"command": "pytest"}, "cwd": 5, "agent_type": 7}')
    assert rc == 0 and json.loads(out)['hookSpecificOutput']['permissionDecision'] == 'deny'


# tokenizer edge cases
@pytest.mark.parametrize('command,expected', [
    ('echo "unterminated pytest', PASS),
    ('pytest "unterminated', LOCK),
    ("echo 'a' && pytest", LOCK),
    ('echo "a && pytest"', PASS),
    ('echo a \\\n  && pytest', LOCK),
    ('pytest 2>&1 | tail -5', LOCK),
    ('ls 2>&1 | grep pytest', PASS),
    ('x=$(pytest)', LOCK),
    ('echo `pytest`', LOCK),
    ('cmd1 &\npytest', LOCK),
    ('echo @"\npytest\n"@', PASS),
    ('bash -c "pytest"', PASS),  # documented limit: nested shells are not parsed
    ('(((((', PASS),
    ('&&&&; ;|', PASS),
])
def test_tokenizer_edges(command, expected):
    result = verdict(command)
    assert result == expected


def test_huge_command_is_fast_and_safe():
    command = ' && '.join(['echo "pytest"'] * 2000) + ' && pytest'
    started = time.perf_counter()
    result = verdict(command)
    assert result == LOCK
    assert time.perf_counter() - started < 5


# G6: wiring and speed
def test_registered_in_hooks_json_for_bash_and_powershell_like_the_other_gates():
    hooks = json.loads((HOOKS / 'hooks.json').read_text(encoding='utf-8'))['hooks']['PreToolUse']
    entries = [e for e in hooks if any('heavy_run_gate.py' in h['command'] for h in e['hooks'])]
    assert len(entries) == 1
    assert entries[0]['matcher'] == 'Bash|PowerShell'
    hook = entries[0]['hooks'][0]
    assert hook['command'] == 'cd "${CLAUDE_PLUGIN_ROOT}/hooks"; ./run-hook.cmd heavy_run_gate.py; exit $LASTEXITCODE'
    assert hook['timeout'] == 10 and hook['onFailure'] == 'continue'


def test_hook_runs_in_under_300_ms_in_process():
    """The start-up of an interpreter is not ours; measure the work of one call with a long command."""
    sys.path.insert(0, str(HOOKS))
    import heavy_run_gate
    command = 'cd a && FOO=1 uv run pytest -x tests/a.py | tail -5 && ' + 'echo "x" && ' * 200 + 'ls'
    started = time.perf_counter()
    for _ in range(20):
        heavy_run_gate.inspect(command, [], [], True)
    per_call = (time.perf_counter() - started) / 20
    assert per_call < 0.05


def test_hook_process_time_under_300_ms():
    payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'cd a && uv run pytest -x tests/a.py'}})
    best = 1e9
    for _ in range(5):
        started = time.perf_counter()
        subprocess.run([sys.executable, '-I', str(GATE)], input=payload, capture_output=True, text=True, timeout=30)
        best = min(best, time.perf_counter() - started)
    assert best < 0.3


@pytest.mark.parametrize(('command', 'expected'), [
    # Heredoc bodies are data: a runner inside one is not a launch, even when the heredoc never ends.
    ('cat <<EOF\nnotes\npytest tests/a.py', PASS),
    ('cat <<EOF\nline one\npytest tests/a.py\nEOF\necho ok', PASS),
    # Skipping a quoted "$(...)" must stop at its real end, so the runner after it is still seen.
    ('x="$(echo a\\)b)"; pytest tests/a.py', LOCK),
    ('x="$(echo \\"q)"; pytest tests/a.py', LOCK),
    ('msg="$(cat <<EOF\nhello "odd\nEOF\n)"; pytest tests/a.py', LOCK),
])
def test_heredoc_and_substitution_edges(command, expected):
    got = verdict(command)
    assert got == expected, command


# Round audit-r0, Fable M1: the wrapped command is everything after the first `--` of orion-run, whatever its options
def orion_run_options():
    """(option string, takes a value) of every option of orion_run.parse_args, read from the real parser."""
    sys.path.insert(0, str(HOOKS))
    import argparse
    import orion_run
    seen = []
    original = argparse.ArgumentParser.parse_args

    def spy(self, args=None, namespace=None):
        seen.append(self)
        return original(self, args, namespace)

    argparse.ArgumentParser.parse_args = spy
    try:
        orion_run.parse_args([])
    finally:
        argparse.ArgumentParser.parse_args = original
    options = []
    for action in seen[0]._actions:
        for flag in action.option_strings:
            if flag not in ('-h', '--help'):
                options.append((flag, action.nargs != 0))
    return options


def test_orion_run_option_list_is_read_from_its_parser():
    flags = {flag for flag, _ in orion_run_options()}
    assert {'--label', '--wait-max', '--cpu', '--ram', '--exclusive'} <= flags


@pytest.mark.parametrize('flag,valued', orion_run_options())
@pytest.mark.parametrize('form', ['{flag} {value}', '{flag}={value}'])
@pytest.mark.parametrize('inner', ['pytest -x -q', 'python -m pytest', 'npm test', 'coverage run -m pytest'])
def test_every_orion_run_option_still_denies_a_workers_full_suite(flag, valued, form, inner):
    if not valued and '=' in form:
        pytest.skip('a flag without a value has no = form')
    given = form.format(flag=flag, value='2') if valued else flag
    command = 'orion-run %s -- %s' % (given, inner)
    assert verdict(command, agent='software-engineer') == WORKER
    assert verdict(command) == PASS  # the main session may run it


def test_options_after_the_first_double_dash_belong_to_the_wrapped_command():
    narrow = 'orion-run --cpu 2 -- python -I round_guard.py red-green --base r1 --expect X -- pytest tests/test_a.py'
    assert verdict(narrow, agent='software-engineer') == PASS
    assert verdict('orion-run --exclusive -- pytest tests/test_a.py -x', agent='software-engineer') == PASS
    assert verdict('orion-run --cpu 2 -- pytest tests/test_a.py -x --exclusive', agent='software-engineer') == PASS


def test_orion_run_without_a_double_dash_launches_nothing():
    assert verdict('orion-run --cpu 2 pytest', agent='software-engineer') == PASS


# Round audit-r0, Fable M2: everyday launch forms of a runner
NEW_LAUNCHES = [
    'yarn jest', 'yarn jest src/a.test.ts', 'yarn vitest', 'pnpm vitest run', 'pnpm jest', 'bun vitest', 'yarn run vitest',
    'npm run jest', 'pnpm playwright test', 'pnpm exec jest', 'npx jest', 'pnpm dlx vitest',
    'coverage run -m pytest', 'coverage run --source=src -m pytest tests', 'coverage run --source src -m pytest',
    'coverage run -p -m pytest', 'coverage run --module pytest', 'python -m coverage run -m pytest tests',
    'coverage --debug=x run -m pytest', 'uv run coverage run -m pytest',
    'python -m unittest', 'python -m unittest discover', 'python -m unittest discover -s tests', 'python -m unittest tests.test_a',
    'python3 -I -m unittest -v', 'uv run -- pytest', 'uv run --with x -- pytest', 'poetry run -- pytest', 'uvx tox',
    'tox', 'tox -e py311', 'nox -s tests', 'python -m tox', 'python -m nox', 'uv run tox', 'pipx run nox',
    '$out = pytest', 'FOO=1 tox -p',
]

# PowerShell only: assignments and script blocks
NEW_POWERSHELL_LAUNCHES = [
    '$out = python -m pytest hooks/tests 2>&1', '$out= python -m pytest', '$r = (pytest)', '$r += pytest', '$r = & pytest',
    '$r = & "C:\\venv\\Scripts\\python.exe" -m pytest',
    'Measure-Command { pytest }', 'Measure-Command {pytest}', 'Measure-Command { python -m pytest hooks/tests }',
    'try { pytest } catch { }', 'try { pytest } finally { Pop-Location }', 'try { Push-Location x; npm test } catch { throw }',
    'try { git status } catch { pytest }', 'try { } finally { pytest }', '& { pytest }', '& { cd web; npm test }',
    'Start-Job { pytest }', 'Invoke-Command -ScriptBlock { yarn jest }', '1..3 | % { pytest }',
    'if ($true) {pytest}', 'foreach ($f in $files) { coverage run -m pytest $f }', '$t = Measure-Command { tox }',
    '$null = pytest', '$out = Measure-Command { pnpm vitest run } 2>&1',
]

NEW_MENTIONS = [
    'echo "$out = pytest"', "echo '$x = pytest'", 'git commit -m "yarn jest and coverage run -m pytest and tox"',
    'grep -rn "unittest discover" docs', 'cat tox.ini', 'ls .tox', 'rm -rf .tox .nox',
    'coverage report', 'coverage html', 'coverage combine', 'coverage run script.py', 'coverage run --source=src app.py',
    'python -m coverage report', 'python -m unittest --help', 'python -m unittest -h', 'tox --version', 'tox --help',
    'tox --listenvs', 'nox --list', 'nox --version', 'yarn install', 'yarn add -D vitest', 'pnpm add -D jest', 'pnpm install',
    'yarn jest --help', 'pnpm vitest --version', 'pip install tox nox', 'uv add tox', 'uv run -- python script.py',
    'uv run -- echo pytest', 'python -m unittest_helper', 'python -m tox_helper', 'echo tox', 'which tox', 'git log -- tox.ini',
    'npm run build', 'npm run vitest-docs', 'yarn build', 'bun install',
]

NEW_POWERSHELL_MENTIONS = [
    'Write-Host "{ pytest }"', 'Write-Host "$out = pytest"', '$out = "pytest"', "$x = 'tox'", '$out = Get-Content pytest.ini',
    '$out = git log --oneline', 'Measure-Command { Get-Content pytest.ini }', 'Measure-Command { git status }',
    'try { git status } catch { Write-Host pytest }', 'try { Get-Content tox.ini } finally { Pop-Location }',
    '& { Get-ChildItem }', '$h = @{ a = 1; b = "pytest" }', 'Write-Host ${env:HOME}', '$x = $y', '$n = 1 + 2',
    '$r = Select-String -Path *.py -Pattern "pytest"', '$out = pip install pytest', '$out = python -m pytest --collect-only',
    '$out = pytest --version', 'Start-Job { Get-Date }', "Invoke-Command -ScriptBlock { echo 'yarn jest' }",
]


@pytest.mark.parametrize('command', NEW_LAUNCHES)
def test_more_runner_launch_forms_are_denied(command):
    assert verdict(command) == LOCK
    assert verdict(command, tool='PowerShell') == LOCK
    assert verdict(command, agent='software-engineer') in (LOCK, WORKER)


@pytest.mark.parametrize('command', NEW_POWERSHELL_LAUNCHES)
def test_powershell_assignments_and_script_blocks_are_denied(command):
    assert verdict(command, tool='PowerShell') == LOCK


@pytest.mark.parametrize('command', NEW_MENTIONS)
def test_more_mentions_and_information_calls_pass(command):
    assert verdict(command) == PASS
    assert verdict(command, tool='PowerShell') == PASS


@pytest.mark.parametrize('command', NEW_POWERSHELL_MENTIONS)
def test_powershell_mentions_and_blocks_without_a_runner_pass(command):
    assert verdict(command, tool='PowerShell') == PASS


def test_replacement_puts_orion_run_before_the_runner_inside_a_script_block_and_after_an_assignment():
    reason = reason_of('$out = python -m pytest hooks/tests 2>&1', tool='PowerShell')
    assert 'Run instead: $out = orion-run -- python -m pytest hooks/tests 2>&1 . ' in reason
    reason = reason_of('Measure-Command { pytest tests/a.py }', tool='PowerShell')
    assert 'Run instead: Measure-Command { orion-run -- pytest tests/a.py } . ' in reason


@pytest.mark.parametrize('command', [
    'orion-run -- coverage run -m pytest', 'orion-run -- python -m unittest discover', 'orion-run -- tox',
    'orion-run -- tox -e py311', 'orion-run -- nox -s tests', 'orion-run -- yarn jest', 'orion-run -- pnpm vitest run',
    'orion-run -- uv run -- pytest', 'orion-run --cpu 2 -- python -m unittest',
])
def test_workers_full_suite_forms_are_denied_through_orion_run(command):
    assert verdict(command, agent='software-engineer') == WORKER
    assert verdict(command) == PASS


@pytest.mark.parametrize('command', [
    'orion-run -- coverage run -m pytest tests/test_a.py', 'orion-run -- python -m unittest tests.test_a',
    'orion-run -- python -m unittest discover -s tests/unit', 'orion-run -- yarn jest src/a.test.ts',
    'orion-run -- pnpm vitest run src/a.test.ts', 'orion-run -- uv run -- pytest tests/test_a.py -x',
    'orion-run --cpu 2 -- coverage run --source=src -m pytest -n 2 tests/test_a.py',
])
def test_workers_narrow_runs_pass_through_orion_run(command):
    assert verdict(command, agent='software-engineer') == PASS


# Round audit-a-r1
HASHTABLE_MENTIONS = [
    "$pkg.devDependencies = @{ jest = '^29.0.0' }",
    "$deps = @{ pytest = '8.3'; tox = '4.0' }",
    '$h = @{ vitest = 1 }',
    '[pscustomobject]@{ tox = 1 } | Format-Table',
    "$deps = @{\n  pytest = '8.3'\n  nox = '2024'\n}",
    "$d = @{ 'jest' = 1; coverage = 2 }",
    '$cfg += @{ karma = 1 }',
]


@pytest.mark.parametrize('command', HASHTABLE_MENTIONS)
def test_powershell_hashtable_entries_are_data_not_launches(command):
    assert verdict(command, tool='PowerShell') == PASS


def test_powershell_hashtable_next_to_a_real_launch_still_denies():
    assert verdict('$h = @{ jest = 1 }; pytest tests/a.py', tool='PowerShell') == LOCK
    assert verdict('Measure-Command { pytest } ; $h = @{ tox = 1 }', tool='PowerShell') == LOCK


# survivors of round audit-a-r1 (the reviewer's rows): assignment word, `-eq` comparison, -mMODULE
@pytest.mark.parametrize('command,tool,agent,want', [
    ('$out= pytest tests/test_a.py -q', 'PowerShell', None, LOCK),
    ("if ($name -eq 'pytest') { Write-Host ok }", 'PowerShell', None, PASS),
    ("$list -contains 'tox'", 'PowerShell', None, PASS),
    ('orion-run -- python -mpytest', 'Bash', 'software-engineer', WORKER),
    ('orion-run -- python -mpytest tests/test_a.py -x', 'Bash', 'software-engineer', PASS),
])
def test_survivor_rows(command, tool, agent, want):
    assert verdict(command, tool=tool, agent=agent) == want


@pytest.mark.parametrize('command', ['tox -l', 'tox -a', 'nox -l', 'tox --listenvs', 'nox --list'])
def test_runner_information_flags_pass(command):
    assert verdict(command) == PASS


@pytest.mark.parametrize('command', ['pytest -l tests/test_a.py', 'pytest -l', 'tox -e py311', 'nox -s tests', 'jest -l'])
def test_dash_l_is_information_only_for_tox_and_nox(command):
    assert verdict(command) == LOCK


@pytest.mark.parametrize('command', ['python -Im pytest tests', 'python -um pytest', 'python -Bm pytest', 'python -IBm pytest',
                                     'python3 -Impytest', 'python -Im unittest', 'python -Im coverage run -m pytest'])
def test_python_flag_clusters_ending_in_m_run_the_module(command):
    assert verdict(command) == LOCK


@pytest.mark.parametrize('command', ['python -Im pip install pytest', 'python -Im venv x', 'python -Imc pytest',
                                     'python -cm pytest', 'python -Wm pytest', 'python -Xm pytest', 'python -Im', 'python -I'])
def test_python_flag_clusters_for_other_modules_pass(command):
    assert verdict(command) == PASS


def test_workers_python_cluster_form_is_a_full_suite_through_orion_run():
    assert verdict('orion-run -- python -Im pytest', agent='software-engineer') == WORKER
    assert verdict('orion-run -- python -Im pytest tests/test_a.py', agent='software-engineer') == PASS


@pytest.mark.parametrize('command', ['hatch test', 'hatch test tests/a.py', 'hatch -v test', 'npm it', 'npm install-test',
                                     'npm cit', 'pnpm it', 'deno test', 'deno test src/a_test.ts', 'uv run hatch test'])
def test_more_runners_are_launches(command):
    assert verdict(command) == LOCK


@pytest.mark.parametrize('command', ['hatch env show', 'hatch run lint', 'hatch build', 'deno fmt', 'deno run main.ts',
                                     'deno test --help', 'npm install', 'npm init', 'npm run build', 'hatch test --help'])
def test_other_hatch_deno_npm_commands_pass(command):
    assert verdict(command) == PASS


def test_workers_hatch_deno_npm_it_full_suites_are_denied_through_orion_run():
    for command in ('orion-run -- hatch test', 'orion-run -- npm it', 'orion-run -- deno test'):
        assert verdict(command, agent='software-engineer') == WORKER, command
    assert verdict('orion-run -- hatch test tests/test_a.py', agent='software-engineer') == PASS


# Round audit-a-r2 minors
@pytest.mark.parametrize('command', ['hatch run pytest', 'hatch run python -m pytest tests', 'hatch run pytest tests/a.py',
                                     'hatch run test', 'hatch run test:pytest', 'hatch run test:cov', 'deno task test',
                                     'deno task test:unit', 'hatch -v run test', 'tox -e py311 -- -l', 'tox -- -l',
                                     'nox -s tests -- -l', 'python -Pm pytest', 'python -Rm pytest', 'python -IPRm pytest'])
def test_round_two_launch_forms_are_denied(command):
    assert verdict(command) == LOCK


@pytest.mark.parametrize('command', ['tox list', 'tox l', 'tox config', 'tox c', 'tox config -e py311', 'nox --list-sessions',
                                     'nox --list', 'tox -l', 'hatch run lint', 'hatch run fmt', 'deno task build',
                                     'deno task start', 'hatch run testdata:build', 'python -Pm pip install x',
                                     'python -Rm venv x'])
def test_round_two_information_and_other_forms_pass(command):
    assert verdict(command) == PASS


def test_workers_round_two_forms_through_orion_run():
    assert verdict('orion-run -- hatch test tests/test_a.py -x', agent='software-engineer') == PASS
    assert verdict('orion-run -- hatch run pytest tests/test_a.py', agent='software-engineer') == PASS
    for command in ('orion-run -- tox -- -l', 'orion-run -- tox -e py311 -- -l', 'orion-run -- hatch run test',
                    'orion-run -- deno task test', 'orion-run -- hatch run pytest', 'orion-run -- python -Pm pytest'):
        assert verdict(command, agent='software-engineer') == WORKER, command
    assert verdict('orion-run -- tox list', agent='software-engineer') == PASS


# Gate false positives (2026-12-16): lint tools and round_guard red-green are decided on what they really run
SCENE_HEAVY = {'heavy_commands': [r'tests.(pieces|scene)([^A-Za-z0-9_]|$)']}
SE = 'software-engineer'
GUARD = 'python -I plugins/orion/skills/correction-round/scripts/round_guard.py red-green --base r1 --expect "x" '
GUARD_OPTS = '--workdir W --scope software --overlay software/tests/scene/test_x.py --cwd software'


@pytest.mark.parametrize('command', [
    'uv run ruff check src/a.py tests/scene/test_x.py',
    'uv run ruff format tests/scene/test_x.py',
    'uv run pyright src/a.py tests/pieces/test_y.py',
    'ruff check tests/scene/test_x.py',
    'poetry run mypy tests/scene/test_x.py',
    'python -m black tests/scene/test_x.py',
    'python -m ruff check tests/pieces/',
    'npx eslint tests/scene/a.ts',
    'npx prettier --check tests/scene/a.ts',
    'uvx ruff check tests/scene/test_x.py',
    'tsc --noEmit tests/scene/a.ts',
    'orion-run -- uv run ruff check tests/scene/test_x.py',
])
@pytest.mark.parametrize('agent', [None, SE])
def test_lint_tools_never_match_heavy_commands(tmp_path, command, agent):
    assert verdict(command, agent=agent, project=config(tmp_path, SCENE_HEAVY)) == PASS


@pytest.mark.parametrize('command, expected', [
    ('uv run ruff check src; python tests/scene/run.py', LOCK),
    ('uv run ruff check src && python tests/scene/run.py', LOCK),
    ('ruff check src | python tests/scene/run.py', LOCK),
    ('uv run ruff check src; pytest', LOCK),
    ('uv run ruff check src && pytest tests/', LOCK),
    ('python tests/scene/run.py', LOCK),
    ('uv run python tests/pieces/run.py', LOCK),
])
def test_lint_prefix_does_not_hide_a_heavy_command(tmp_path, command, expected):
    assert verdict(command, project=config(tmp_path, SCENE_HEAVY)) == expected


@pytest.mark.parametrize('command', [
    GUARD + GUARD_OPTS + ' -- python -m pytest tests/scene/test_x.py -x',
    'orion-run -- ' + GUARD + GUARD_OPTS + ' -- python -m pytest tests/scene/test_x.py -x',
])
def test_round_guard_decides_on_the_inner_command(tmp_path, command):
    project = config(tmp_path, SCENE_HEAVY)
    through = command.startswith('orion-run')
    assert verdict(command, agent=SE, project=project) == (PASS if through else LOCK)


def test_round_guard_lock_message_puts_orion_run_before_round_guard(tmp_path):
    command = GUARD + GUARD_OPTS + ' -- python -m pytest tests/scene/test_x.py -x'
    reason = reason_of(command, project=config(tmp_path, SCENE_HEAVY))
    assert 'orion-run -- python -I plugins/orion/skills/correction-round/scripts/round_guard.py red-green' in reason


@pytest.mark.parametrize('inner', ['python -m pytest', 'python -m pytest tests/', 'python tests/scene/run.py'])
def test_round_guard_with_a_full_suite_or_heavy_inner_is_denied_for_a_worker(tmp_path, inner):
    project = config(tmp_path, SCENE_HEAVY)
    through = 'orion-run -- ' + GUARD + GUARD_OPTS + ' -- ' + inner
    assert verdict(through, agent=SE, project=project) == WORKER
    assert verdict(GUARD + GUARD_OPTS + ' -- ' + inner, agent=SE, project=project) == WORKER


def test_round_guard_option_values_never_trigger(tmp_path):
    command = GUARD + GUARD_OPTS + ' -- python -m black src/a.py'
    assert verdict(command, agent=SE, project=config(tmp_path, SCENE_HEAVY)) == PASS


def test_round_guard_without_separator_keeps_the_text_match(tmp_path):
    project = config(tmp_path, SCENE_HEAVY)
    assert verdict(GUARD + GUARD_OPTS, project=project) == LOCK
    assert verdict('orion-run -- ' + GUARD + GUARD_OPTS, agent=SE, project=project) == WORKER


# Correction round gate-fp-r1: a lint launch is still matched against heavy_commands, minus the files it is given
@pytest.mark.parametrize('command, pattern', [
    ('tsc -b', r'\btsc\b'),
    ('mypy .', r'\bmypy\b'),
    ('node -e 1 | tsc', r'\btsc\b'),
    ('uv run mypy --strict .', r'\bmypy\b'),
    ('./node_modules/.bin/tsc -b', r'\btsc\b'),
])
def test_lint_launch_still_matches_a_heavy_command_naming_the_program(tmp_path, command, pattern):
    project = config(tmp_path, {'heavy_commands': [pattern]})
    assert verdict(command, project=project) == LOCK
    assert verdict(command, agent=SE, project=project) == WORKER


@pytest.mark.parametrize('command', [
    'uv run ruff check src/a.py tests/scene/test_x.py',
    'ruff check tests\\scene\\test_x.py',
    'mypy tests/scene',
    'mypy --config-file tests.scene.ini src',
])
def test_lint_launch_files_are_hidden_from_heavy_commands(tmp_path, command):
    assert verdict(command, agent=SE, project=config(tmp_path, SCENE_HEAVY)) == PASS


def test_lint_launch_ignores_a_pattern_written_against_its_files(tmp_path):
    # Documented trade-off: for a lint program, words with a slash or a file extension never reach heavy_commands,
    # so a pattern for a heavy lint run must name the program and its options (for example `\\btsc\\b.*--build`).
    project = config(tmp_path, {'heavy_commands': [r'\btsc\b.*packages/big']})
    assert verdict('tsc -p packages/big', project=project) == PASS


def test_heavy_segment_after_a_lint_prefix_is_denied_for_a_worker(tmp_path):
    project = config(tmp_path, SCENE_HEAVY)
    assert verdict('black --check . && pytest tests', agent=SE, project=project) == WORKER


def test_heavy_segment_after_a_lint_prefix_is_denied_in_powershell(tmp_path):
    project = config(tmp_path, SCENE_HEAVY)
    assert verdict('ruff check; pytest', tool='PowerShell', project=project) == LOCK


def test_round_guard_inner_of_no_words_is_none():
    sys.path.insert(0, str(HOOKS))
    try:
        import heavy_run_gate
    finally:
        sys.path.remove(str(HOOKS))
    assert heavy_run_gate.round_guard_inner([]) is None


# Gate false positives round 2 (2026-12-16): loop word lists are data, read-only file tools, `$VAR -m <module>`
@pytest.mark.parametrize('command', [
    'for f in tests/scene/a.py tests/scene/b.py; do grep -n x $f; done',
    'for f in tests/scene/a.py; do\n  cat $f\ndone',
    'orion-run -- for f in tests/scene/a.py; do echo $f; done',
    'while read f; do wc -l tests/scene/a.py; done < tests/scene/list.txt',
    'case tests/scene/a.py in *.py) echo py;; esac',
    'select f in tests/scene/a.py; do echo $f; done',
    'foreach ($f in tests/scene/a.py, tests/scene/b.py) { Write-Host $f }',
])
@pytest.mark.parametrize('agent', [None, SE])
def test_loop_word_lists_are_data(tmp_path, command, agent):
    powershell = command.startswith('foreach')
    assert verdict(command, tool='PowerShell' if powershell else 'Bash', agent=agent,
                   project=config(tmp_path, SCENE_HEAVY)) == PASS


@pytest.mark.parametrize('command, agent, expected', [
    ('for f in a b; do pytest tests; done', SE, WORKER),
    ('for f in a b; do pytest tests; done', None, LOCK),
    ('for f in a b; do pytest tests/scene/test_x.py; done', None, LOCK),
    ('for f in a b; do python tests/scene/run.py; done', SE, WORKER),
    ('for f in a b; do python tests/scene/run.py $f; done', None, LOCK),
    ('for f in $(pytest tests); do echo $f; done', None, LOCK),
    ('foreach ($f in tests/scene/a.py) { pytest tests }', SE, WORKER),
])
def test_a_heavy_command_in_a_loop_body_is_still_denied(tmp_path, command, agent, expected):
    tool = 'PowerShell' if command.startswith('foreach') else 'Bash'
    assert verdict(command, tool=tool, agent=agent, project=config(tmp_path, SCENE_HEAVY)) == expected


@pytest.mark.parametrize('command', [
    'cmp tests/scene/a.py tests/scene/b.py', 'file tests/scene/a.py', 'stat tests/scene/a.py', 'du -sh tests/scene/',
    'xxd tests/scene/a.py', 'od -c tests/scene/a.py', 'md5sum tests/scene/a.py', 'sha256sum tests/scene/a.py',
    'realpath tests/scene/a.py', 'dirname tests/scene/a.py', 'basename tests/scene/a.py', 'readlink tests/scene/a.py',
    'tree tests/scene', 'iconv -f latin1 -t utf8 tests/scene/a.py', 'dos2unix tests/scene/a.py',
    'unix2dos tests/scene/a.py', 'git-lfs ls-files tests/scene',
])
@pytest.mark.parametrize('agent', [None, SE])
def test_read_only_file_tools_pass(tmp_path, command, agent):
    assert verdict(command, agent=agent, project=config(tmp_path, SCENE_HEAVY)) == PASS


@pytest.mark.parametrize('command, agent, expected', [
    ('$PY -m pytest tests/scene/test_x.py::t', None, LOCK),
    ('${PY} -m pytest tests/scene/test_x.py::t', None, LOCK),
    ('"$PY" -m pytest tests/scene/test_x.py::t', None, LOCK),
    ('$PY -m pytest tests/scene/test_x.py::t', SE, LOCK),
    ('orion-run -- $PY -m pytest tests/scene/test_x.py::t', SE, PASS),
    ('orion-run -- ${PY} -m pytest tests/scene/test_x.py -x', None, PASS),
    ('orion-run -- $PY -m pytest', SE, WORKER),
    ('orion-run -- $PY -m pytest tests/', SE, WORKER),
    ('$PY -m pytest', SE, WORKER),
    ('$PY -m pytest', None, LOCK),
    ('$PY -m ruff check tests/scene/test_x.py', SE, PASS),
    ('$R check tests/scene/test_x.py', SE, WORKER),
    ('$R check tests/scene/test_x.py', None, LOCK),
    ('$PY -c "x" tests/scene/test_x.py', None, LOCK),
    ('$PY tests/scene/run.py', None, LOCK),
    ('$PY -m other tests/scene/test_x.py', None, LOCK),
])
def test_variable_program_with_dash_m_is_judged_like_python(tmp_path, command, agent, expected):
    assert verdict(command, agent=agent, project=config(tmp_path, SCENE_HEAVY)) == expected


@pytest.mark.parametrize('command, expected', [
    ('& $py -m pytest tests/scene/test_x.py::t', LOCK),
    ('orion-run -- $py -m pytest tests/scene/test_x.py::t', PASS),
    ('& $env:PY -m pytest tests/scene/test_x.py::t', LOCK),
])
def test_powershell_call_operator_with_a_variable_program(tmp_path, command, expected):
    assert verdict(command, tool='PowerShell', agent=SE, project=config(tmp_path, SCENE_HEAVY)) == expected


@pytest.mark.parametrize('command', [
    'cd tests/scene && ls', 'cd /abs/tests/scene; grep -n x a.py', 'pushd tests/scene', 'popd',
    'export PYTHONPATH=tests/scene', 'unset X; cat tests/scene/a.py',
])
@pytest.mark.parametrize('agent', [None, SE])
def test_cd_and_environment_builtins_never_match_heavy_commands(tmp_path, command, agent):
    assert verdict(command, agent=agent, project=config(tmp_path, SCENE_HEAVY)) == PASS


@pytest.mark.parametrize('command, agent, expected', [
    ('cd tests/scene && pytest tests', SE, WORKER),
    ('cd tests/scene && pytest tests/scene/test_x.py', None, LOCK),
    ('export A=1; python tests/scene/run.py', None, LOCK),
])
def test_cd_prefix_does_not_hide_a_heavy_command(tmp_path, command, agent, expected):
    assert verdict(command, agent=agent, project=config(tmp_path, SCENE_HEAVY)) == expected


@pytest.mark.parametrize('command, tool', [
    ('case $x in a) pytest tests;; esac', 'Bash'),
    ('select x in a; do pytest tests; done', 'Bash'),
    ('Set-Location x; pytest tests', 'PowerShell'),
    ('$env:PY -m pytest tests', 'PowerShell'),
])
def test_bodies_behind_trusted_heads_are_still_judged(command, tool):
    assert verdict(command, tool=tool) == LOCK
