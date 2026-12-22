"""Tests for the plugin-only hooks: reviewer gate, namespaced split gate, session start, usage log and monitor.
Run: python -m pytest hooks/tests -q   (from the plugin folder)"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[2]
HOOKS = PLUGIN / 'hooks'


def run(script, payload, env=None, args=()):
    r = subprocess.run([sys.executable, '-I', str(script), *args], input=json.dumps(payload) if payload is not None else '',
                       capture_output=True, text=True, env={**os.environ, **(env or {})}, timeout=30)
    return r.returncode, r.stdout, r.stderr


@pytest.mark.parametrize('agent,path,rc', [
    ('orion:architecture-reviewer', '.claude/agent-memory/architecture-reviewer/MEMORY.md', 0),
    ('orion:architecture-reviewer', '.cache/reviewer/a1.py', 0),
    ('architecture-reviewer', '.tmp/x.py', 0),
    ('orion:architecture-reviewer', '.claude/agent-memory/orion-architecture-reviewer/MEMORY.md', 0),
    ('orion:architecture-reviewer', '.claude/agent-memory/orion-software-engineer/MEMORY.md', 2),
    ('orion:architecture-reviewer', 'src/app.py', 2),
    ('orion:architecture-reviewer', '../outside.txt', 2),
    ('orion:architecture-reviewer', '.cache/../src/app.py', 2),
    ('orion:architecture-reviewer', '.claude/agent-memory/software-engineer/MEMORY.md', 2),
    ('orion:software-engineer', 'src/app.py', 0),
    ('', 'src/app.py', 0),
])
def test_reviewer_write_gate(tmp_path, agent, path, rc):
    payload = {'tool_name': 'Write', 'tool_input': {'file_path': path}, 'cwd': str(tmp_path)}
    if agent:
        payload['agent_type'] = agent
    assert run(HOOKS / 'reviewer_write_gate.py', payload, env={'CLAUDE_PROJECT_DIR': str(tmp_path)})[0] == rc


def gate(agent, path, project, cwd, tool='Write'):
    key = 'notebook_path' if tool == 'NotebookEdit' else 'file_path'
    payload = {'tool_name': tool, 'tool_input': {key: str(path)}, 'cwd': str(cwd), 'agent_type': agent}
    return run(HOOKS / 'reviewer_write_gate.py', payload, env={'CLAUDE_PROJECT_DIR': str(project)})


def make_link(link, target):
    """Directory junction on Windows (no privilege needed), symlink elsewhere."""
    if os.name == 'nt':
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)], check=True, capture_output=True)
    else:
        os.symlink(target, link, target_is_directory=True)


@pytest.fixture
def repo_and_worktree(tmp_path):
    main = tmp_path / 'main'
    wt = tmp_path / 'wt'
    gitdir = main / '.git' / 'worktrees' / 'wt'
    gitdir.mkdir(parents=True)
    (gitdir / 'commondir').write_text('../..\n')
    wt.mkdir()
    (wt / '.git').write_text(f'gitdir: {gitdir}\n')
    return main, wt


def test_gate_worktree_outside_project_dir_allows_tmp(repo_and_worktree, tmp_path):
    """M1 reproduction: CLAUDE_PROJECT_DIR stays at the main checkout, cwd and target are in the worktree."""
    main, wt = repo_and_worktree
    assert gate('orion:architecture-reviewer', wt / '.tmp' / 'r.md', main, wt)[0] == 0
    assert gate('orion:architecture-reviewer', wt / 'src' / 'x.py', main, wt)[0] == 2


def test_gate_worktree_found_from_target_when_cwd_is_elsewhere(repo_and_worktree, tmp_path):
    main, wt = repo_and_worktree
    other = tmp_path / 'other'
    other.mkdir()
    assert gate('orion:researcher', wt / '.tmp' / 'research' / 'x.md', main, other)[0] == 0
    assert gate('orion:researcher', wt / 'src' / 'x.py', main, other)[0] == 2


def test_gate_foreign_repo_is_not_a_root(tmp_path):
    main = tmp_path / 'main'
    (main / '.git').mkdir(parents=True)
    foreign = tmp_path / 'foreign'
    (foreign / '.git').mkdir(parents=True)
    rc, _, err = gate('orion:architecture-reviewer', foreign / '.tmp' / 'x.md', main, main)
    assert rc == 2 and 'blocked' in err


def test_gate_cwd_memory_folder_when_project_dir_differs(tmp_path):
    """Live sibling of M1: the agent memory lives under the session cwd, not under CLAUDE_PROJECT_DIR."""
    proj, cwd = tmp_path / 'proj', tmp_path / 'cwd'
    proj.mkdir(), cwd.mkdir()
    mem = cwd / '.claude' / 'agent-memory' / 'orion-architecture-reviewer' / 'MEMORY.md'
    assert gate('orion:architecture-reviewer', mem, proj, cwd)[0] == 0


@pytest.mark.parametrize('agent,path,rc', [
    ('orion:researcher', '.tmp/research/x.md', 0),
    ('researcher', '.tmp/research/x.md', 0),
    ('orion:researcher', 'src/x.py', 2),
    ('orion:researcher', '.tmp/x.md', 2),
    ('orion:researcher', '.tmp/research/../../src/x.py', 2),
    ('orion:researcher', '.claude/agent-memory/orion-architecture-reviewer/MEMORY.md', 2),
    ('orion:qa-engineer', '.tmp/qa/2026-11-27-x/summary.md', 0),
    ('qa-engineer', '.tmp/qa/a.png', 0),
    ('orion:qa-engineer', 'src/app.py', 2),
    ('orion:qa-engineer', '.tmp/research/x.md', 2),
    ('orion:qa-engineer', 'e2e/login.spec.ts', 0),
    ('orion:qa-engineer', 'tests/e2e/login.test.js', 0),
    ('orion:qa-engineer', 'src/login.spec.ts', 2),
    ('orion:qa-engineer', 'tests/helpers.py', 2),
    ('orion:qa-engineer', 'tests/../src/login.spec.ts', 2),
    ('orion:qa-engineer', '../other/tests/a.spec.ts', 2),
    ('orion:architecture-reviewer', '.tmp/qa/x.md', 0),
    ('orion:architecture-reviewer', '..\\outside.txt', 2),
    ('orion:architecture-reviewer', '.tmpx/a.py', 2),
])
def test_per_agent_write_gate(tmp_path, agent, path, rc):
    assert gate(agent, path, tmp_path, tmp_path)[0] == rc


def test_gate_qa_cannot_modify_an_existing_spec_or_test(tmp_path):
    """QA may create a new spec, never overwrite one that exists (it reads untrusted pages)."""
    (tmp_path / 'tests').mkdir()
    existing = tmp_path / 'tests' / 'unit.test.js'
    existing.write_text('original')
    assert gate('orion:qa-engineer', 'tests/unit.test.js', tmp_path, tmp_path)[0] == 2
    assert gate('orion:qa-engineer', 'tests/new.test.js', tmp_path, tmp_path)[0] == 0
    assert existing.read_text() == 'original'


@pytest.mark.parametrize('agent', ['orion:researcher', 'orion:qa-engineer', 'orion:architecture-reviewer'])
@pytest.mark.parametrize('tool_input', ['a string', ['x'], 5])
def test_gate_blocks_a_tool_input_that_is_not_an_object(tmp_path, agent, tool_input):
    payload = {'tool_name': 'Write', 'tool_input': tool_input, 'cwd': str(tmp_path), 'agent_type': agent}
    assert run(HOOKS / 'reviewer_write_gate.py', payload, env={'CLAUDE_PROJECT_DIR': str(tmp_path)})[0] == 2


def test_gate_notebook_path_is_checked(tmp_path):
    assert gate('orion:researcher', 'nb.ipynb', tmp_path, tmp_path, tool='NotebookEdit')[0] == 2
    assert gate('orion:researcher', '.tmp/research/nb.ipynb', tmp_path, tmp_path, tool='NotebookEdit')[0] == 0


@pytest.mark.parametrize('agent', ['orion:researcher', 'orion:qa-engineer', 'orion:architecture-reviewer'])
def test_gate_fails_closed_without_path_or_root(tmp_path, agent):
    payload = {'tool_name': 'Write', 'tool_input': {}, 'cwd': str(tmp_path), 'agent_type': agent}
    assert run(HOOKS / 'reviewer_write_gate.py', payload, env={'CLAUDE_PROJECT_DIR': str(tmp_path)})[0] == 2
    payload = {'tool_name': 'Write', 'tool_input': {'file_path': '.tmp/research/x.md'}, 'agent_type': agent}
    env = {k: v for k, v in os.environ.items() if k != 'CLAUDE_PROJECT_DIR'}
    r = subprocess.run([sys.executable, '-I', str(HOOKS / 'reviewer_write_gate.py')], input=json.dumps(payload),
                       capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 2


def test_gate_unreadable_input_passes():
    assert run(HOOKS / 'reviewer_write_gate.py', None)[0] == 0


@pytest.mark.parametrize('agent,folder', [('orion:researcher', '.tmp/research'), ('orion:architecture-reviewer', '.tmp'),
                                          ('orion:qa-engineer', '.tmp/qa')])
def test_gate_junction_out_of_the_allowed_folder_is_blocked(tmp_path, agent, folder):
    proj, outside = tmp_path / 'proj', tmp_path / 'outside'
    (proj / Path(folder).parent).mkdir(parents=True, exist_ok=True)
    outside.mkdir()
    (outside / 'victim.txt').write_text('original')
    make_link(proj / folder, outside)
    assert gate(agent, f'{folder}/victim.txt', proj, proj)[0] == 2
    assert gate(agent, f'{folder}/new.txt', proj, proj)[0] == 2
    assert (outside / 'victim.txt').read_text() == 'original' and not (outside / 'new.txt').exists()


def test_gate_junction_inside_project_to_src_is_blocked(tmp_path):
    proj = tmp_path / 'proj'
    (proj / 'src').mkdir(parents=True)
    (proj / '.tmp').mkdir()
    make_link(proj / '.tmp' / 'research', proj / 'src')
    assert gate('orion:researcher', '.tmp/research/x.py', proj, proj)[0] == 2


def test_gate_relative_path_is_pinned_to_cwd_not_to_either_root(tmp_path):
    """Codex P4: project dir and cwd differ; `.tmp` is a real folder under the project dir but a junction out of the
    project under the cwd. The tool acts on the cwd, so the write must be blocked (it used to pass via the project dir)."""
    proj, cwd, outside = tmp_path / 'proj', tmp_path / 'cwd', tmp_path / 'outside'
    (proj / '.tmp').mkdir(parents=True)
    cwd.mkdir()
    outside.mkdir()
    make_link(cwd / '.tmp', outside)
    assert gate('orion:architecture-reviewer', '.tmp/new.txt', proj, cwd)[0] == 2
    assert not (outside / 'new.txt').exists()
    # Same relative path, honest cwd: allowed (the pinned target is inside an allowed folder).
    assert gate('orion:architecture-reviewer', '.tmp/new.txt', cwd, proj)[0] == 0


@pytest.mark.parametrize('path', ['C:x.txt', '/x/.tmp/a.md', '\\x\\.tmp\\a.md'])
def test_gate_denies_a_relative_spelling_that_cannot_be_pinned(tmp_path, path):
    if os.name != 'nt' and path.startswith('C:'):
        pytest.skip('drive-relative spelling is Windows only')
    assert gate('orion:architecture-reviewer', path, tmp_path, tmp_path)[0] == 2


@pytest.mark.parametrize('agent,rel', [('orion:architecture-reviewer', '.cache/x.py'), ('orion:researcher', '.tmp/research/x.md')])
def test_gate_cwd_equal_to_home_is_not_a_trusted_root(tmp_path, agent, rel):
    """Fable p5: with the session in the home folder, `~/.cache/` must not become writable."""
    home = tmp_path / 'home'
    home.mkdir()
    env = {'HOME': str(home), 'USERPROFILE': str(home), 'CLAUDE_PROJECT_DIR': str(home)}
    for target in (rel, str(home / rel)):
        payload = {'tool_name': 'Write', 'tool_input': {'file_path': target}, 'cwd': str(home), 'agent_type': agent}
        assert run(HOOKS / 'reviewer_write_gate.py', payload, env=env)[0] == 2
    # A project below home keeps working.
    proj = home / 'proj'
    proj.mkdir()
    payload = {'tool_name': 'Write', 'tool_input': {'file_path': rel}, 'cwd': str(proj), 'agent_type': agent}
    assert run(HOOKS / 'reviewer_write_gate.py', payload, env={**env, 'CLAUDE_PROJECT_DIR': str(proj)})[0] == 0


def test_gate_home_root_denial_explains_itself(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    env = {'HOME': str(home), 'USERPROFILE': str(home), 'CLAUDE_PROJECT_DIR': str(home)}
    payload = {'tool_name': 'Write', 'tool_input': {'file_path': str(home / '.tmp' / 'a.md')}, 'cwd': str(home),
               'agent_type': 'orion:architecture-reviewer'}
    rc, _, err = run(HOOKS / 'reviewer_write_gate.py', payload, env=env)
    assert rc == 2
    assert 'project root is your home folder' in err and 'start the session in a project folder' in err
    # An ordinary denial in a real project carries no home-folder note.
    proj = home / 'proj'
    proj.mkdir()
    rc, _, err = gate('orion:architecture-reviewer', 'src/app.py', proj, proj)
    assert rc == 2 and 'home folder' not in err


def _gate_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location('reviewer_write_gate_under_test', HOOKS / 'reviewer_write_gate.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_is_allowed_relative_path_without_cwd_needs_exactly_one_root(tmp_path):
    mod = _gate_module()
    one, two = tmp_path / 'one', tmp_path / 'two'
    one.mkdir()
    two.mkdir()
    agent = 'architecture-reviewer'
    assert mod.is_allowed(agent, '.tmp/a.md', [str(one)], None) is True
    assert mod.is_allowed(agent, 'src/a.py', [str(one)], None) is False
    assert mod.is_allowed(agent, '.tmp/a.md', [str(one), str(two)], None) is False
    assert mod.is_allowed(agent, '.tmp/a.md', [str(one), None], None) is True  # a missing root is not a second root


@pytest.mark.parametrize('agent', ['software-engineer', 'orion:software-engineer'])
def test_split_gate_blocks_namespaced_and_bare(agent):
    blocked = run(HOOKS / 'split_task_gate.py', {'tool_name': 'Agent', 'tool_input': {'subagent_type': agent, 'prompt': 'do it'}})
    ok = run(HOOKS / 'split_task_gate.py', {'tool_name': 'Agent', 'tool_input': {'subagent_type': agent, 'prompt': 'Task: 1 of 3\nRisk: Low (trigger: docs)\nTests: area\ndo it'}})
    assert blocked[0] == 2 and ok[0] == 0


def test_session_start_emits_valid_short_context():
    rc, out, _ = run(HOOKS / 'session_start.py', {'hook_event_name': 'SessionStart'})
    d = json.loads(out)
    ctx = d['hookSpecificOutput']['additionalContext']
    assert rc == 0 and d['hookSpecificOutput']['hookEventName'] == 'SessionStart'
    assert 'orion:risk-levels' in ctx and 'Task: N of M' in ctx
    assert 'commit' not in ctx.lower().replace('before the stage is approved', ''), 'commits belong to the environment, not the plugin'
    assert len(ctx) < 3000, 'keep the always-on text short'


def test_usage_log_and_monitor_flag_skipped_review(tmp_path):
    env = {'USERPROFILE': str(tmp_path), 'HOME': str(tmp_path), 'CLAUDE_PROJECT_DIR': 'F:/demo'}
    base = {'session_id': 's1', 'cwd': 'F:/demo'}
    run(HOOKS / 'usage_log.py', {**base, 'tool_name': 'Agent', 'tool_input': {'subagent_type': 'orion:software-engineer', 'prompt': 'Task: 1 of 1', 'model': 'sonnet'}}, env)
    run(HOOKS / 'usage_log.py', {**base, 'tool_name': 'Bash', 'tool_input': {'command': 'git commit -m x'}}, env)
    run(HOOKS / 'usage_log.py', {**base, 'tool_name': 'Read', 'tool_input': {}}, env)
    rows = [json.loads(l) for l in (tmp_path / '.claude' / 'state' / 'orion-usage.jsonl').read_text(encoding='utf-8').splitlines()]
    assert [r['event'] for r in rows] == ['agent'], 'commits are not logged'
    rc, out, _ = run(PLUGIN / 'skills' / 'process-monitor' / 'scripts' / 'monitor.py', None, env, args=('--project', 'demo'))
    assert rc == 0 and 'NO-RISK-SKILL' in out and 'NO-REVIEWER' in out
    assert 'NO-TASK-LINE' not in out and 'COMMIT' not in out


def test_monitor_ok_when_process_followed(tmp_path):
    env = {'USERPROFILE': str(tmp_path), 'HOME': str(tmp_path), 'CLAUDE_PROJECT_DIR': 'F:/demo'}
    base = {'session_id': 's2', 'cwd': 'F:/demo'}
    run(HOOKS / 'usage_log.py', {**base, 'tool_name': 'Skill', 'tool_input': {'skill': 'orion:risk-levels'}}, env)
    run(HOOKS / 'usage_log.py', {**base, 'tool_name': 'Agent', 'tool_input': {'subagent_type': 'orion:software-engineer', 'prompt': 'Task: single, reason: one small module'}}, env)
    run(HOOKS / 'usage_log.py', {**base, 'tool_name': 'Agent', 'tool_input': {'subagent_type': 'orion:architecture-reviewer', 'prompt': 'review'}}, env)
    out = run(PLUGIN / 'skills' / 'process-monitor' / 'scripts' / 'monitor.py', None, env, args=('--project', 'demo'))[1]
    assert 'flags=ok' in out


def test_hooks_json_has_no_commit_or_push_gate():
    text = (HOOKS / 'hooks.json').read_text(encoding='utf-8')
    assert 'commit' not in text and 'push' not in text


# ---- launcher run-hook.cmd and hooks.json wiring -------------------------------------------------------------------

SH = shutil.which('sh')
BASH = (str(Path(SH).with_name('bash.exe')) if SH else None) if os.name == 'nt' else shutil.which('bash')  # never WSL bash on Windows
LAUNCHER = HOOKS / 'run-hook.cmd'
NO_PYTHON_LINE = ('Orion hooks need Python 3.9 or newer: install it or put python/python3 on PATH; '
                  'the gates are off.')
GATE_PAYLOAD = {'tool_name': 'Write', 'tool_input': {'file_path': 'src/x.py'}, 'cwd': '.', 'agent_type': 'orion:researcher'}
COMMAND = 'cd "${CLAUDE_PLUGIN_ROOT}/hooks"; ./run-hook.cmd %s; exit $LASTEXITCODE'


def hooks_json():
    return json.loads((HOOKS / 'hooks.json').read_text(encoding='utf-8'))['hooks']


def all_hook_entries():
    return [h for entries in hooks_json().values() for e in entries for h in e['hooks']]


def launch_sh(script, payload, path_dirs, cache):
    """The Unix part of the launcher, with PATH limited to `path_dirs` (stub interpreters) and its own cache folder."""
    Path(cache).mkdir(exist_ok=True)  # the stub PATH has no mkdir
    env = {**os.environ, 'PATH': os.pathsep.join(str(d) for d in path_dirs), 'CLAUDE_PLUGIN_DATA': str(cache)}
    r = subprocess.run([SH, str(LAUNCHER), script], input=json.dumps(payload), capture_output=True,
                       text=True, env=env, timeout=30)
    return r.returncode, r.stdout, r.stderr


def stub_python(folder, name, body):
    folder.mkdir(exist_ok=True)
    stub = folder / name
    stub.write_text('#!/bin/sh\n' + body + '\n', encoding='utf-8')
    stub.chmod(0o755)
    return folder


def real_python_stub(folder, name):
    return stub_python(folder, name, f'exec "{Path(sys.executable).as_posix()}" "$@"')


def test_every_hook_has_a_timeout_and_goes_through_the_launcher_by_name():
    entries = all_hook_entries()
    assert entries and all(isinstance(h.get('timeout'), int) and h['timeout'] > 0 for h in entries)
    for h in entries:
        script = re.fullmatch(r'cd "\$\{CLAUDE_PLUGIN_ROOT\}/hooks"; \./run-hook\.cmd (\w+\.py); exit \$LASTEXITCODE',
                              h['command'])
        assert script, h['command']
        assert (HOOKS / script.group(1)).is_file() and h['command'] == COMMAND % script.group(1)
    assert not any('python' in h['command'] for h in entries)


def test_pretooluse_hooks_never_block_when_they_fail():
    """Without Git Bash a failing PreToolUse hook blocks the tool call unless onFailure is continue (hooks docs)."""
    entries = [h for e in hooks_json()['PreToolUse'] for h in e['hooks']]
    assert len(entries) == 5  # split_task_gate, workflow_gate, research_source_gate, heavy_run_gate, reviewer_write_gate
    assert all(h.get('onFailure') == 'continue' for h in entries), 'PreToolUse hook without onFailure continue'


def test_hooks_keep_the_shell_form_not_the_exec_form():
    """Exec form (`args`) cannot run the .cmd launcher and has no per-platform command (README, 2026-11-27 measurements)."""
    for h in all_hook_entries():
        assert 'args' not in h and h['command'].startswith('cd "${CLAUDE_PLUGIN_ROOT}/hooks"; ./run-hook.cmd ')


def test_existing_timeouts_are_kept():
    by_script = {re.search(r'run-hook\.cmd (\w+\.py)', h['command']).group(1): h['timeout'] for h in all_hook_entries()}
    assert by_script['rounds_reminder.py'] == 15 and by_script['rounds_log.py'] == 30
    assert by_script['session_start.py'] == 10 and by_script['reviewer_write_gate.py'] == 10


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_runs_the_hook_and_passes_stdin_and_exit_code(tmp_path):
    rc, _, err = launch_sh('reviewer_write_gate.py', {**GATE_PAYLOAD, 'cwd': str(tmp_path)},
                           [real_python_stub(tmp_path / 'bin', 'python')], tmp_path / 'cache')
    assert rc == 2 and 'blocked' in err


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_without_python_prints_one_visible_line_for_session_start(tmp_path):
    empty = tmp_path / 'empty'
    empty.mkdir()
    rc, out, _ = launch_sh('session_start.py', {}, [empty], tmp_path / 'cache')
    assert rc == 0 and out.strip() == NO_PYTHON_LINE
    assert not (tmp_path / 'cache' / 'orion-hooks-python.txt').exists(), 'nothing is cached when no Python is found'


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_without_python_is_silent_for_other_hooks(tmp_path):
    empty = tmp_path / 'empty'
    empty.mkdir()
    assert launch_sh('reviewer_write_gate.py', GATE_PAYLOAD, [empty], tmp_path / 'cache') == (0, '', '')


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_falls_back_to_python3_when_python_is_missing(tmp_path):
    rc, out, _ = launch_sh('session_start.py', {}, [real_python_stub(tmp_path / 'bin', 'python3')], tmp_path / 'cache')
    assert rc == 0 and 'orion:risk-levels' in out


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_skips_a_python_that_does_not_run(tmp_path):
    """A Microsoft Store style stub exists on PATH but fails: it must not count as Python."""
    rc, out, _ = launch_sh('session_start.py', {}, [stub_python(tmp_path / 'bin', 'python3', 'exit 9')], tmp_path / 'cache')
    assert rc == 0 and out.strip() == NO_PYTHON_LINE


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
@pytest.mark.parametrize('name', ['python', 'python3'])
def test_launcher_rejects_python_older_than_3_9(tmp_path, name):
    """The stub answers the version probe like Python 3.8 (exit 1) and would exit 0 on a real run."""
    old = stub_python(tmp_path / 'bin', name, 'case "$*" in *version_info*) exit 1;; esac\nexit 0')
    rc, out, _ = launch_sh('session_start.py', {}, [old], tmp_path / 'cache')
    assert rc == 0 and out.strip() == NO_PYTHON_LINE
    assert launch_sh('reviewer_write_gate.py', GATE_PAYLOAD, [old], tmp_path / 'cache') == (0, '', '')


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_asks_for_python_3_9_not_3_11(tmp_path):
    """The stub passes the probe only when it asks for (3, 9); a real run then exits 7, which the launcher passes on."""
    probe = 'case "$*" in *version_info*) case "$*" in *"(3, 9)"*) exit 0;; *) exit 1;; esac;; esac\nexit 7'
    rc, _, _ = launch_sh('reviewer_write_gate.py', GATE_PAYLOAD, [stub_python(tmp_path / 'bin', 'python', probe)],
                         tmp_path / 'cache')
    assert rc == 7


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_prefers_python_and_accepts_a_later_candidate(tmp_path):
    """A python that fails the probe is skipped and the next candidate is used."""
    old = stub_python(tmp_path / 'old', 'python', 'case "$*" in *version_info*) exit 1;; esac\nexit 0')
    good = real_python_stub(tmp_path / 'good', 'python3')
    rc, out, _ = launch_sh('session_start.py', {}, [old, good], tmp_path / 'cache')
    assert rc == 0 and 'orion:risk-levels' in out


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_caches_the_interpreter_and_skips_the_probe_next_time(tmp_path):
    log = tmp_path / 'probes.log'
    body = f'case "$*" in *version_info*) echo probe >> "{log.as_posix()}";; esac\nexec "{Path(sys.executable).as_posix()}" "$@"'
    bin_dir = stub_python(tmp_path / 'bin', 'python', body)
    for _ in range(3):
        assert launch_sh('reviewer_write_gate.py', {**GATE_PAYLOAD, 'cwd': str(tmp_path)}, [bin_dir], tmp_path / 'cache')[0] == 2
    assert log.read_text().count('probe') == 1
    assert (tmp_path / 'cache' / 'orion-hooks-python.txt').read_text().strip().endswith('python')


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_re_resolves_when_the_cached_interpreter_is_gone(tmp_path):
    cache = tmp_path / 'cache'
    cache.mkdir()
    (cache / 'orion-hooks-python.txt').write_text(str(tmp_path / 'gone' / 'python') + '\n')
    rc, _, err = launch_sh('reviewer_write_gate.py', {**GATE_PAYLOAD, 'cwd': str(tmp_path)},
                           [real_python_stub(tmp_path / 'bin', 'python')], cache)
    assert rc == 2 and 'blocked' in err
    assert 'gone' not in (cache / 'orion-hooks-python.txt').read_text()


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_session_start_ignores_a_cached_interpreter_that_exists_but_is_broken(tmp_path):
    """C1: a stub that exits 1 is cached; session_start probes again, runs the real Python and fixes the cache."""
    cache = tmp_path / 'cache'
    cache.mkdir()
    broken = stub_python(tmp_path / 'broken', 'python', 'exit 1') / 'python'
    (cache / 'orion-hooks-python.txt').write_bytes(broken.as_posix().encode() + chr(10).encode())
    real = real_python_stub(tmp_path / 'bin', 'python')
    rc, out, _ = launch_sh('session_start.py', {}, [real], cache)
    assert rc == 0 and 'orion:risk-levels' in out
    assert (cache / 'orion-hooks-python.txt').read_text().strip().endswith('bin/python')


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_session_start_with_a_broken_cache_and_no_python_warns_and_deletes_the_cache(tmp_path):
    cache = tmp_path / 'cache'
    cache.mkdir()
    broken = stub_python(tmp_path / 'broken', 'python', 'exit 1') / 'python'
    (cache / 'orion-hooks-python.txt').write_bytes(broken.as_posix().encode() + chr(10).encode())
    rm_exe = shutil.which('rm') or (str(Path(SH).with_name('rm.exe')) if SH else None)
    if not rm_exe or not Path(rm_exe).exists():
        pytest.skip('rm not available')
    rm = Path(rm_exe).as_posix()
    only_rm = stub_python(tmp_path / 'only_rm', 'rm', f'exec "{rm}" "$@"')  # no Python; rm is the one tool on PATH
    rc, out, _ = launch_sh('session_start.py', {}, [only_rm], cache)
    assert rc == 0 and out.strip() == NO_PYTHON_LINE
    assert not (cache / 'orion-hooks-python.txt').exists()


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_other_hooks_keep_using_the_cache_without_probing(tmp_path):
    """Only session_start re-probes: a gate hook runs the cached interpreter as is (fast path)."""
    cache = tmp_path / 'cache'
    cache.mkdir()
    (cache / 'orion-hooks-python.txt').write_bytes(Path(sys.executable).as_posix().encode() + chr(10).encode())
    empty = tmp_path / 'empty'
    empty.mkdir()  # no Python on PATH: only the cache can find one
    rc, _, err = launch_sh('reviewer_write_gate.py', {**GATE_PAYLOAD, 'cwd': str(tmp_path)}, [empty], cache)
    assert rc == 2 and 'blocked' in err


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
def test_launcher_does_not_cache_when_no_cache_folder_is_known(tmp_path):
    """C2: CLAUDE_PLUGIN_DATA, XDG_CACHE_HOME and HOME all unset: nothing is written, never a shared /tmp/.cache."""
    bin_dir = real_python_stub(tmp_path / 'bin', 'python')
    env = {k: v for k, v in os.environ.items() if k not in ('CLAUDE_PLUGIN_DATA', 'XDG_CACHE_HOME', 'HOME')}
    env['PATH'] = str(bin_dir)
    before = set(Path(tmp_path).rglob('*'))
    shared = Path(tempfile.gettempdir()) / '.cache' / 'orion-hooks-python.txt'
    shared_before = shared.read_text() if shared.exists() else None
    r = subprocess.run([SH, str(LAUNCHER), 'session_start.py'], input='{}', capture_output=True, text=True, env=env,
                       cwd=tmp_path, timeout=30)
    assert r.returncode == 0 and 'orion:risk-levels' in r.stdout
    assert set(Path(tmp_path).rglob('*')) == before, 'no cache file anywhere under the working folder'
    assert (shared.read_text() if shared.exists() else None) == shared_before, 'no write to the shared temp folder'


@pytest.mark.skipif(SH is None, reason='needs sh (Git Bash on Windows)')
@pytest.mark.parametrize('name', ['../x.py', 'sub/x.py', '..\\x.py', 'x.txt', '.hidden.py', 'x y.py', 'x;y.py', '',
                                  'missing.py'])
def test_launcher_refuses_anything_but_a_plain_py_name_in_its_folder(tmp_path, name):
    log = tmp_path / 'ran.log'
    bin_dir = stub_python(tmp_path / 'bin', 'python', f'echo ran >> "{log.as_posix()}"')
    rc, out, err = launch_sh(name, {}, [bin_dir], tmp_path / 'cache')
    assert rc == 0 and out == '' and 'run-hook.cmd:' in err
    assert not log.exists(), 'no interpreter may run for a refused name'


WIN = os.name == 'nt'


def launch_cmd(script, payload, path, cache):
    """The Windows part of the launcher through cmd.exe, with PATH limited to `path` and its own cache folder."""
    env = {**os.environ, 'PATH': path, 'CLAUDE_PLUGIN_DATA': str(cache)}
    r = subprocess.run([os.environ['ComSpec'], '/c', str(LAUNCHER), script], input=json.dumps(payload),
                       capture_output=True, text=True, env=env, timeout=60)
    return r.returncode, r.stdout, r.stderr


def python_path():
    return os.pathsep.join([str(Path(os.environ['SystemRoot']) / 'System32'), str(Path(sys.executable).parent)])


@pytest.mark.skipif(not WIN, reason='the cmd part runs on Windows only')
def test_windows_part_runs_the_hook_keeps_the_exit_code_and_caches_the_interpreter(tmp_path):
    cache = tmp_path / 'cache'
    cache.mkdir()
    for _ in range(2):
        rc, _, err = launch_cmd('reviewer_write_gate.py', {**GATE_PAYLOAD, 'cwd': str(tmp_path)}, python_path(), cache)
        assert rc == 2 and 'blocked' in err
    cached = (cache / 'orion-hooks-python.txt').read_text().strip()
    assert Path(cached).is_file() and Path(cached).name.lower() == 'python.exe'
    assert not list(cache.glob('*.tmp')), 'the temporary cache file is moved into place'


@pytest.mark.skipif(not WIN, reason='the cmd part runs on Windows only')
def test_windows_part_uses_the_cache_and_re_resolves_a_stale_one(tmp_path):
    cache = tmp_path / 'cache'
    cache.mkdir()
    (cache / 'orion-hooks-python.txt').write_text(str(tmp_path / 'gone' / 'python.exe') + '\r\n')
    rc, _, err = launch_cmd('reviewer_write_gate.py', {**GATE_PAYLOAD, 'cwd': str(tmp_path)}, python_path(), cache)
    assert rc == 2 and 'blocked' in err and 'gone' not in (cache / 'orion-hooks-python.txt').read_text()
    # a good cache is used without any PATH search: PATH has no Python at all
    rc, _, err = launch_cmd('reviewer_write_gate.py', {**GATE_PAYLOAD, 'cwd': str(tmp_path)},
                            str(Path(os.environ['SystemRoot']) / 'System32'), cache)
    assert rc == 2 and 'blocked' in err


def broken_cached_interpreter(tmp_path):
    cache = tmp_path / 'cache'
    cache.mkdir()
    stub = tmp_path / 'broken.bat'
    stub.write_text('@exit /b 1\r\n', newline='')
    (cache / 'orion-hooks-python.txt').write_text(str(stub) + '\r\n')
    return cache


@pytest.mark.skipif(not WIN, reason='the cmd part runs on Windows only')
def test_windows_part_session_start_ignores_a_broken_cached_interpreter(tmp_path):
    cache = broken_cached_interpreter(tmp_path)
    rc, out, _ = launch_cmd('session_start.py', {}, python_path(), cache)
    assert rc == 0 and 'orion:risk-levels' in out
    assert 'broken.bat' not in (cache / 'orion-hooks-python.txt').read_text()


@pytest.mark.skipif(not WIN, reason='the cmd part runs on Windows only')
def test_windows_part_session_start_with_a_broken_cache_and_no_python_warns_and_deletes_the_cache(tmp_path):
    cache = broken_cached_interpreter(tmp_path)
    rc, out, _ = launch_cmd('session_start.py', {}, str(Path(os.environ['SystemRoot']) / 'System32'), cache)
    assert rc == 0 and out.strip() == NO_PYTHON_LINE
    assert not (cache / 'orion-hooks-python.txt').exists()


@pytest.mark.skipif(not WIN, reason='the cmd part runs on Windows only')
def test_windows_part_other_hooks_keep_using_the_cache_without_probing(tmp_path):
    cache = broken_cached_interpreter(tmp_path)
    rc, _, _ = launch_cmd('reviewer_write_gate.py', GATE_PAYLOAD, python_path(), cache)
    assert rc == 1 and 'broken.bat' in (cache / 'orion-hooks-python.txt').read_text()


@pytest.mark.skipif(not WIN, reason='the cmd part runs on Windows only')
def test_windows_part_without_python_is_visible_for_session_start_and_silent_otherwise(tmp_path):
    path = str(Path(os.environ['SystemRoot']) / 'System32')
    rc, out, _ = launch_cmd('session_start.py', {}, path, tmp_path / 'cache')
    assert rc == 0 and out.strip() == NO_PYTHON_LINE
    assert launch_cmd('reviewer_write_gate.py', GATE_PAYLOAD, path, tmp_path / 'cache') == (0, '', '')
    assert not (tmp_path / 'cache' / 'orion-hooks-python.txt').exists()


@pytest.mark.skipif(not WIN, reason='the cmd part runs on Windows only')
@pytest.mark.parametrize('name', ['..\\x.py', 'sub\\x.py', 'x.txt', 'missing.py', ''])
def test_windows_part_refuses_anything_but_a_plain_py_name_in_its_folder(tmp_path, name):
    rc, out, err = launch_cmd(name, GATE_PAYLOAD, python_path(), tmp_path / 'cache')
    assert rc == 0 and out == '' and 'run-hook.cmd:' in err


# ---- the real hooks.json command, through real shells, from a plugin folder whose path has a space ------------------

def plugin_copy(tmp_path, folder='John Doe'):
    root = tmp_path / folder / 'plugin'
    shutil.copytree(HOOKS, root / 'hooks', ignore=shutil.ignore_patterns('tests', '__pycache__'))
    return root


def real_command(root, script='reviewer_write_gate.py'):
    entry = next(h for h in all_hook_entries() if f' {script};' in h['command'] or f'/{script}"' in h['command'])
    return entry['command'].replace('${CLAUDE_PLUGIN_ROOT}', str(root).replace('\\', '/'))


def run_shell(argv, payload, tmp_path):
    env = {**os.environ, 'PATH': python_dir_first(), 'CLAUDE_PLUGIN_DATA': str(tmp_path / 'cache'),
           'CLAUDE_PROJECT_DIR': str(tmp_path)}
    (tmp_path / 'cache').mkdir(exist_ok=True)
    r = subprocess.run(argv, input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=60)
    return r.returncode, r.stdout, r.stderr


def python_dir_first():
    return str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH']


SHELLS = [pytest.param(lambda c: [BASH, '-c', c], id='bash', marks=pytest.mark.skipif(not BASH, reason='no bash')),
          pytest.param(lambda c: [shutil.which('pwsh'), '-NoProfile', '-Command', c], id='pwsh',
                       marks=pytest.mark.skipif(not shutil.which('pwsh'), reason='no pwsh')),
          pytest.param(lambda c: [shutil.which('powershell'), '-NoProfile', '-Command', c], id='powershell5',
                       marks=pytest.mark.skipif(not WIN or not shutil.which('powershell'), reason='Windows PowerShell only'))]


@pytest.mark.skipif(not WIN, reason='the cmd part is what runs under Git Bash and PowerShell on Windows')
@pytest.mark.parametrize('shell', SHELLS)
@pytest.mark.parametrize('folder', ['John Doe', 'plain'])
def test_real_hook_command_blocks_from_a_plugin_folder_with_a_space(tmp_path, shell, folder):
    """Regression: a full-path argument broke cmd quoting here and, with onFailure continue, silently turned the gate off."""
    root = plugin_copy(tmp_path, folder)
    rc, _, err = run_shell(shell(real_command(root)), {**GATE_PAYLOAD, 'cwd': str(tmp_path)}, tmp_path)
    assert rc == 2 and 'blocked' in err, f'gate not blocking from the {folder} folder: rc {rc}, {err[:150]}'
