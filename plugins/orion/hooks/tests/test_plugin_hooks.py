"""Tests for the plugin-only hooks: reviewer gate, namespaced split gate, session start, usage log and monitor.
Run: python -m pytest hooks/tests -q   (from the plugin folder)"""
import json
import os
import subprocess
import sys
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


@pytest.mark.parametrize('agent', ['software-engineer', 'orion:software-engineer'])
def test_split_gate_blocks_namespaced_and_bare(agent):
    blocked = run(HOOKS / 'split_task_gate.py', {'tool_name': 'Agent', 'tool_input': {'subagent_type': agent, 'prompt': 'do it'}})
    ok = run(HOOKS / 'split_task_gate.py', {'tool_name': 'Agent', 'tool_input': {'subagent_type': agent, 'prompt': 'Task: 1 of 3\ndo it'}})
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
