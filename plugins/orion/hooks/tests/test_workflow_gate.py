"""Tests for hooks/workflow_gate.py: ask before a Workflow call that names Orion's worker."""
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1]
GATE = HOOKS / 'workflow_gate.py'
sys.path.insert(0, str(HOOKS))
import split_task_gate  # noqa: E402
import workflow_gate  # noqa: E402  (in-process, so orion-mutate can prove it loads the copy under test)

NAMES_WORKER = "await agent('do it', {agentType: 'orion:software-engineer'})"
OTHER = "await agent('do it', {agentType: 'orion:architecture-reviewer'}); await agent('x', {agentType: 'researcher'})"


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """A repo with a nested folder and a private user config folder."""
    project = tmp_path / 'project'
    (project / '.git').mkdir(parents=True)
    user = tmp_path / 'home' / '.claude'
    user.mkdir(parents=True)
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(project))
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(user))
    return project, user


@pytest.fixture
def run(dirs, monkeypatch, capsys):
    """run(tool_input, cwd=None, payload=None) -> (exit code, stdout, stderr); calls main() in-process."""
    def _run(tool_input=None, cwd=None, payload=None):
        if payload is None:
            payload = {'tool_name': 'Workflow', 'tool_input': tool_input, 'cwd': str(cwd or dirs[0])}
        text = payload if isinstance(payload, str) else json.dumps(payload)
        monkeypatch.setattr(sys, 'stdin', io.TextIOWrapper(io.BytesIO(text.encode('utf-8')), encoding='utf-8'))
        rc = workflow_gate.main()
        captured = capsys.readouterr()
        return rc, captured.out, captured.err
    return _run


def asks(result):
    rc, out, err = result
    assert rc == 0 and err == ''
    d = json.loads(out)
    assert set(d) == {'hookSpecificOutput'}
    h = d['hookSpecificOutput']
    assert h['hookEventName'] == 'PreToolUse' and h['permissionDecision'] == 'ask'
    return h['permissionDecisionReason']


SILENT = (0, '', '')


def saved(root, filename, text):
    folder = root / 'workflows'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(text, encoding='utf-8')
    return folder / filename


@pytest.mark.parametrize('quoted', ["'software-engineer'", '"software-engineer"', '`software-engineer`',
                                    "'orion:software-engineer'", '"my-plugin:software-engineer"'])
def test_script_naming_the_worker_asks(run, quoted):
    reason = asks(run({'script': 'await agent(p, {agentType: %s})' % quoted}))
    for word in ('software-engineer', 'brief check', 'Risk', 'Tests', 'Task', 'Agent tool'):
        assert word in reason


@pytest.mark.parametrize('script', [
    OTHER,
    "await agent('the software-engineer must not be used')",
    "// ask a software-engineer later",
    "agentType: 'software-engineering'",
    "agentType: 'my-software-engineer'",
    "agentType: 'software-engineer\"",
    "agentType: 'Explore'",
])
def test_other_scripts_are_silent(run, script):
    assert run({'script': script}) == SILENT


@pytest.mark.parametrize('args', [
    'software-engineer', 'orion:software-engineer', ['a', 'orion:software-engineer'],
    {'a': {'b': [1, None, {'agent': 'software-engineer'}]}}, '{"agent": "software-engineer"}',
])
def test_args_naming_the_worker_asks(run, args):
    asks(run({'script': OTHER, 'args': args}))


@pytest.mark.parametrize('args', [None, 3, [], 'the software-engineer role', {'software-engineer': 1}, ['reviewer']])
def test_other_args_are_silent(run, args):
    assert run({'script': OTHER, 'args': args}) == SILENT


def test_deeply_nested_args_are_walked(run):
    args = 'software-engineer'
    for _ in range(900):
        args = [args]
    asks(run({'args': args}))


def test_script_path_absolute_and_relative_to_cwd(run, dirs):
    project, _ = dirs
    (project / 'sub').mkdir()
    (project / 'sub' / 'w.js').write_text(NAMES_WORKER, encoding='utf-8')
    asks(run({'scriptPath': str(project / 'sub' / 'w.js')}))
    asks(run({'scriptPath': 'w.js'}, cwd=project / 'sub'))


def test_script_path_takes_precedence_over_script_and_name(run, dirs):
    project, _ = dirs
    (project / 'w.js').write_text(OTHER, encoding='utf-8')
    saved(project / '.claude', 'bad.js', NAMES_WORKER)
    assert run({'scriptPath': 'w.js', 'script': NAMES_WORKER, 'name': 'bad'}) == SILENT


def test_name_matches_file_stem_in_project_and_user_folders(run, dirs):
    project, user = dirs
    saved(project / '.claude', 'mine.js', NAMES_WORKER)
    saved(user, 'theirs.js', NAMES_WORKER)
    asks(run({'name': 'mine'}))
    asks(run({'name': 'theirs'}))
    assert run({'name': 'absent'}) == SILENT


def test_name_matches_meta_name_when_the_file_is_called_otherwise(run, dirs):
    saved(dirs[0] / '.claude', 'x.js', "export const meta = {\n  name: 'audit-routes',\n}\n" + NAMES_WORKER)
    asks(run({'name': 'audit-routes'}))
    assert run({'name': 'audit'}) == SILENT


def test_project_workflow_shadows_the_user_one_and_the_closest_folder_wins(run, dirs):
    project, user = dirs
    saved(user, 'n.js', NAMES_WORKER)
    saved(project / '.claude', 'n.js', OTHER)
    assert run({'name': 'n'}) == SILENT
    saved(project / 'pkg' / '.claude', 'n.js', NAMES_WORKER)
    asks(run({'name': 'n'}, cwd=project / 'pkg'))
    assert run({'name': 'n'}) == SILENT


def test_name_found_from_a_nested_cwd(run, dirs, monkeypatch):
    project, _ = dirs
    monkeypatch.delenv('CLAUDE_PROJECT_DIR')
    (project / 'a' / 'b').mkdir(parents=True)
    saved(project / '.claude', 'n.js', NAMES_WORKER)
    asks(run({'name': 'n'}, cwd=project / 'a' / 'b'))


@pytest.mark.parametrize('name', ['../../evil', '..\\..\\evil', 'ABS', '../evil.js', 'evil.js', '', 'a\x00b'])
def test_name_cannot_leave_the_workflows_folder(run, dirs, name):
    project, _ = dirs
    (project / '.claude' / 'workflows').mkdir(parents=True)
    (project / 'evil.js').write_text(NAMES_WORKER, encoding='utf-8')
    name = str(project / 'evil') if name == 'ABS' else name
    assert run({'name': name}) == SILENT


@pytest.mark.parametrize('path', ['missing.js', '.', '\\\\server\\share\\w.js', '//server/share/w.js', 'a\x00b', ''])
def test_unreadable_script_path_is_silent(run, path):
    assert run({'scriptPath': path}) == SILENT


def test_network_script_path_is_never_touched(run, monkeypatch):
    def fail(path):
        raise AssertionError('touched %s' % path)
    monkeypatch.setattr(workflow_gate, 'read_capped', fail)
    for path in ('\\\\server\\share\\w.js', '//server/share/w.js'):
        assert run({'scriptPath': path}) == SILENT


def test_huge_file_is_silent_and_a_file_at_the_cap_is_read(run, dirs):
    big = dirs[0] / 'big.js'
    big.write_text(NAMES_WORKER.ljust(workflow_gate.MAX_BYTES), encoding='utf-8')
    asks(run({'scriptPath': 'big.js'}))
    big.write_text(NAMES_WORKER.ljust(workflow_gate.MAX_BYTES + 1), encoding='utf-8')
    assert run({'scriptPath': 'big.js'}) == SILENT


@pytest.mark.parametrize('payload', [
    'not json', '', '[]', {'tool_name': 'Agent', 'tool_input': {'script': NAMES_WORKER}},
    {'tool_name': 'Workflow', 'tool_input': 'x'}, {'tool_name': 'Workflow'},
    {'tool_name': 'Workflow', 'tool_input': {'script': 5, 'name': 7, 'scriptPath': 9}},
])
def test_odd_input_is_silent(run, payload):
    assert run(payload=payload) == SILENT


def test_internal_error_is_silent(run, monkeypatch):
    monkeypatch.setattr(workflow_gate, 'names_worker', lambda tool_input, cwd, project: 1 / 0)
    assert run({'script': NAMES_WORKER}) == SILENT


def test_gated_agents_come_from_split_task_gate():
    assert workflow_gate.GATED_AGENTS is split_task_gate.GATED_AGENTS


def test_runs_isolated_as_a_script(dirs):
    payload = {'tool_name': 'Workflow', 'tool_input': {'script': NAMES_WORKER}, 'cwd': str(dirs[0])}
    r = subprocess.run([sys.executable, '-I', str(GATE)], input=json.dumps(payload), capture_output=True, text=True,
                       timeout=30)
    asks((r.returncode, r.stdout, r.stderr))


def test_hooks_json_wires_the_gate_on_workflow():
    entries = json.loads((HOOKS / 'hooks.json').read_text(encoding='utf-8'))['hooks']['PreToolUse']
    mine = [e for e in entries if 'workflow_gate.py' in e['hooks'][0]['command']]
    assert [e['matcher'] for e in mine] == ['Workflow']
    hook = mine[0]['hooks'][0]
    assert hook['timeout'] == 10 and hook['onFailure'] == 'continue'


@pytest.mark.parametrize('extra', [{'name': 'absent'}, {'scriptPath': ''}])
def test_a_script_naming_the_worker_asks_beside_an_unused_source(run, extra):
    asks(run({'script': NAMES_WORKER, **extra}))


def test_an_empty_name_never_selects_a_workflow(run, dirs):
    saved(dirs[0] / '.claude', 'x.js', "export const meta = {name: ''}\n" + NAMES_WORKER)
    assert run({'name': ''}) == SILENT


def test_without_a_repository_parent_folders_are_not_searched(run, dirs, tmp_path, monkeypatch):
    monkeypatch.delenv('CLAUDE_PROJECT_DIR')
    monkeypatch.setattr(workflow_gate.Path, 'exists', lambda self: False)  # no .git anywhere above tmp_path
    (tmp_path / 'loose' / 'sub').mkdir(parents=True)
    saved(tmp_path / 'loose' / '.claude', 'n.js', NAMES_WORKER)
    assert run({'name': 'n'}, cwd=tmp_path / 'loose' / 'sub') == SILENT


def test_only_the_first_max_files_of_a_folder_are_looked_at(run, dirs, monkeypatch):
    assert workflow_gate.MAX_FILES == 200 and workflow_gate.MAX_BYTES == 1024 * 1024
    for i in range(workflow_gate.MAX_FILES):
        saved(dirs[0] / '.claude', 'a%03d.js' % i, OTHER)
    saved(dirs[0] / '.claude', 'z.js', NAMES_WORKER)
    assert run({'name': 'z'}) == SILENT
    (dirs[0] / '.claude' / 'workflows' / 'a000.js').unlink()
    asks(run({'name': 'z'}))


@pytest.mark.parametrize('source', ['scriptPath', 'name'])
def test_raw_utf8_payload_is_read_as_utf8(dirs, source):
    folder = dirs[0] / 'revisi\u00f3n-\u65e5\u672c'
    folder.mkdir()
    (folder / 'w.js').write_text(NAMES_WORKER, encoding='utf-8')
    saved(dirs[0] / '.claude', 'x.js', "export const meta = {name: 'auditor\u00eda'}\n" + NAMES_WORKER)
    tool_input = {'scriptPath': str(folder / 'w.js')} if source == 'scriptPath' else {'name': 'auditor\u00eda'}
    payload = {'tool_name': 'Workflow', 'tool_input': tool_input, 'cwd': str(dirs[0])}
    r = subprocess.run([sys.executable, '-I', str(GATE)], input=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                       capture_output=True, timeout=30)
    assert r.stdout, 'NON-ASCII PAYLOAD MISSED'
    asks((r.returncode, r.stdout.decode('utf-8'), r.stderr.decode('utf-8')))
