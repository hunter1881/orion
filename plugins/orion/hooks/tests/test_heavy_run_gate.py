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
    assert 'orion-run -- uv run pytest -x tests/a.py ' in reason
    assert 'echo done' not in reason and 'cd src' not in reason
    assert 'low priority' in reason and 'turn' in reason
    assert reason.count('\n') == 0 and len(reason) < 320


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
