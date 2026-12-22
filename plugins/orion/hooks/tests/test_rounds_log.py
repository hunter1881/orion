"""The rounds-log hook (hooks/rounds_log.py) and the orion-round CLI (hooks/orion_round.py, bin/orion-round*).

Guards:
  * foreground: PostToolUse "completed" writes one row with native model, minutes and tool uses, and tokens summed
    over every request of the subagent transcript (each message id once);
  * background: PostToolUse "async_launched" writes nothing; SubagentStop writes the row from the transcript and the
    launch model; SubagentStop of a foreground agent writes nothing;
  * one row per agent id across re-runs and concurrent hooks; concurrent appends lose nothing;
  * a missing log is created with the header; a configured path is used; an unsafe configured path writes nothing;
  * untracked agent types are ignored unless listed in rounds_tracked_agents; bad input exits 0 silently;
  * the CLI validates every value, refuses an unknown id, keeps other rows byte-identical, keeps non-ASCII text.
Scripts run as processes with the JSON on stdin, as Claude Code runs them.
"""
import csv
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[2]
HOOK = PLUGIN / 'hooks' / 'rounds_log.py'
CLI = PLUGIN / 'hooks' / 'orion_round.py'
HEADER = ('date,stage,round,role,model,level,verdict,blocking,major,minor,red_green,tokens,duration_min,'
          'defects_after_approval,note,agent,tool_uses,mutants\n')
SESSION = 'sess1'


def usage(inp, out, read=0, create=0):
    return {'input_tokens': inp, 'output_tokens': out, 'cache_read_input_tokens': read,
            'cache_creation_input_tokens': create}


def write_transcript(tmp_path, agent_id, entries=None):
    """Subagent transcript next to the main one; default: 2 requests (one repeated per content block), 3 tools."""
    folder = tmp_path / 'sessions' / SESSION / 'subagents'
    folder.mkdir(parents=True, exist_ok=True)
    if entries is None:
        entries = [
            {'type': 'user', 'timestamp': '2026-11-21T10:00:00Z', 'message': {'content': 'go'}},
            {'type': 'assistant', 'timestamp': '2026-11-21T10:01:00Z', 'requestId': 'r1',
             'message': {'id': 'm1', 'model': 'claude-sonnet-x', 'usage': usage(10, 5, 1000, 200),
                         'content': [{'type': 'tool_use', 'id': 't1', 'name': 'Read'}]}},
            {'type': 'assistant', 'timestamp': '2026-11-21T10:01:01Z', 'requestId': 'r1',
             'message': {'id': 'm1', 'model': 'claude-sonnet-x', 'usage': usage(10, 5, 1000, 200),
                         'content': [{'type': 'tool_use', 'id': 't2', 'name': 'Bash'}]}},
            {'type': 'assistant', 'timestamp': '2026-11-21T10:13:00Z', 'requestId': 'r2',
             'message': {'id': 'm2', 'model': 'claude-sonnet-x', 'usage': usage(3, 40, 1300, 7),
                         'content': [{'type': 'tool_use', 'id': 't3', 'name': 'Edit'},
                                     {'type': 'tool_use', 'id': 't4', 'name': 'SubagentHandback'}]}},
        ]
    path = folder / f'agent-{agent_id}.jsonl'
    path.write_text(''.join(json.dumps(e) + '\n' for e in entries), encoding='utf-8')
    return path


# Tokens follow totalTokens (the final request), for continuity with earlier rows.
# Foreground: the native totalTokens of post(). Background: the last request of the default transcript,
# m2 = 3+40+1300+7 = 1350 (the sum over all requests would be 2565).
NATIVE_TOKENS = '4321'
LAST_REQUEST_TOKENS = '1350'


def env_for(tmp_path, project):
    home = tmp_path / 'home'
    home.mkdir(exist_ok=True)
    return {**os.environ, 'CLAUDE_PROJECT_DIR': str(project), 'USERPROFILE': str(home), 'HOME': str(home)}


def hook(tmp_path, project, payload, raw=None):
    data = raw if raw is not None else json.dumps(payload)
    return subprocess.run([sys.executable, '-I', str(HOOK)], input=data.encode('utf-8'), capture_output=True,
                          env=env_for(tmp_path, project), timeout=60)


def cli(tmp_path, project, *args, cwd=None):
    r = subprocess.run([sys.executable, '-I', str(CLI), *args], capture_output=True, env=env_for(tmp_path, project),
                       timeout=60, cwd=cwd)
    return r.returncode, r.stdout.decode('utf-8'), r.stderr.decode('utf-8')


def post(agent_id, status='completed', agent_type='orion:software-engineer', **extra):
    response = {'status': status, 'agentId': agent_id, 'resolvedModel': 'claude-sonnet-x'}
    if status == 'completed':
        response.update(totalDurationMs=754000, totalToolUseCount=3, totalTokens=4321, content=[])
    response.update(extra)
    return {'hook_event_name': 'PostToolUse', 'tool_name': 'Agent', 'session_id': SESSION,
            'transcript_path': str(Path('SESSIONS') / f'{SESSION}.jsonl'),
            'tool_input': {'subagent_type': agent_type, 'prompt': 'Task: single', 'description': 'd'},
            'tool_response': response}


def fix_paths(payload, tmp_path):
    payload['transcript_path'] = str(tmp_path / 'sessions' / f'{SESSION}.jsonl')
    return payload


def stop(tmp_path, agent_id, agent_type='orion:software-engineer'):
    return {'hook_event_name': 'SubagentStop', 'session_id': SESSION, 'agent_id': agent_id, 'agent_type': agent_type,
            'transcript_path': str(tmp_path / 'sessions' / f'{SESSION}.jsonl'), 'stop_hook_active': False,
            'agent_transcript_path': str(tmp_path / 'sessions' / SESSION / 'subagents' / f'agent-{agent_id}.jsonl')}


def rows(log):
    return list(csv.DictReader(io.StringIO(log.read_bytes().decode('utf-8'))))


@pytest.fixture
def project(tmp_path):
    p = tmp_path / 'proj'
    p.mkdir()
    return p


def test_foreground_writes_one_measured_row_and_creates_the_log(tmp_path, project):
    write_transcript(tmp_path, 'a1111')
    r = hook(tmp_path, project, fix_paths(post('a1111'), tmp_path))
    assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')
    log = project / 'ROUNDS.csv'
    assert log.read_bytes().decode('utf-8').startswith(HEADER)
    (row,) = rows(log)
    assert row['agent'] == 'a1111' and row['role'] == 'worker' and row['model'] == 'claude-sonnet-x'
    assert row['tokens'] == NATIVE_TOKENS and row['duration_min'] == '12.6' and row['tool_uses'] == '3'
    assert len(row['date']) == 10 and row['date'][4] == '-'
    for judged in ('stage', 'round', 'level', 'verdict', 'blocking', 'major', 'minor', 'red_green',
                   'defects_after_approval', 'note', 'mutants'):
        assert row[judged] == ''


def test_reviewer_role_and_bare_type(tmp_path, project):
    write_transcript(tmp_path, 'a2222')
    hook(tmp_path, project, fix_paths(post('a2222', agent_type='architecture-reviewer'), tmp_path))
    assert rows(project / 'ROUNDS.csv')[0]['role'] == 'reviewer'


def test_foreground_without_total_tokens_leaves_tokens_empty(tmp_path, project):
    write_transcript(tmp_path, 'a3333')
    payload = fix_paths(post('a3333'), tmp_path)
    del payload['tool_response']['totalTokens']
    hook(tmp_path, project, payload)
    (row,) = rows(project / 'ROUNDS.csv')
    assert row['tokens'] == '' and row['tool_uses'] == '3'


def test_foreground_subagent_stop_writes_nothing(tmp_path, project):
    write_transcript(tmp_path, 'a4444')
    hook(tmp_path, project, stop(tmp_path, 'a4444'))
    assert not (project / 'ROUNDS.csv').exists()


def test_background_flow_writes_at_stop_from_the_transcript(tmp_path, project):
    launch = fix_paths(post('a5555', status='async_launched', resolvedModel='claude-opus-x', outputFile='o'), tmp_path)
    hook(tmp_path, project, launch)
    assert not (project / 'ROUNDS.csv').exists()
    write_transcript(tmp_path, 'a5555')
    r = hook(tmp_path, project, stop(tmp_path, 'a5555'))
    assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')
    (row,) = rows(project / 'ROUNDS.csv')
    assert row['agent'] == 'a5555' and row['model'] == 'claude-opus-x' and row['role'] == 'worker'
    assert row['tokens'] == LAST_REQUEST_TOKENS and row['tool_uses'] == '3' and row['duration_min'] == '13.0'
    assert not list((tmp_path / 'home' / '.claude' / 'state' / 'orion-rounds-pending').iterdir())
    hook(tmp_path, project, stop(tmp_path, 'a5555'))
    assert len(rows(project / 'ROUNDS.csv')) == 1


def test_no_duplicates_on_rerun(tmp_path, project):
    write_transcript(tmp_path, 'a6666')
    for _ in range(3):
        hook(tmp_path, project, fix_paths(post('a6666'), tmp_path))
    assert [r['agent'] for r in rows(project / 'ROUNDS.csv')] == ['a6666']


def test_untracked_types_ignored_unless_configured(tmp_path, project):
    write_transcript(tmp_path, 'a7777')
    hook(tmp_path, project, fix_paths(post('a7777', agent_type='Explore'), tmp_path))
    assert not (project / 'ROUNDS.csv').exists()
    (project / '.claude').mkdir()
    (project / '.claude' / 'orion.json').write_text(json.dumps({'rounds_tracked_agents': ['visual-reviewer']}))
    hook(tmp_path, project, fix_paths(post('a7777', agent_type='Explore'), tmp_path))
    hook(tmp_path, project, fix_paths(post('a8888', agent_type='plug:visual-reviewer'), tmp_path))
    assert [(r['agent'], r['role']) for r in rows(project / 'ROUNDS.csv')] == [('a8888', 'visual-reviewer')]


def test_configured_path_is_used(tmp_path, project):
    (project / '.claude').mkdir()
    (project / '.claude' / 'orion.json').write_text(json.dumps({'rounds_log': 'logs/team rounds.csv'}))
    (project / 'ROUNDS.csv').write_bytes(HEADER.encode())
    hook(tmp_path, project, fix_paths(post('a9999'), tmp_path))
    assert [r['agent'] for r in rows(project / 'logs' / 'team rounds.csv')] == ['a9999']
    assert (project / 'ROUNDS.csv').read_bytes() == HEADER.encode()


@pytest.mark.parametrize('configured', ['../outside.csv', '..\\outside.csv', 'C:/outside.csv', '/outside.csv',
                                        '\\\\?\\C:\\outside.csv', '\\\\localhost\\C$\\outside.csv',
                                        'ROUNDS.csv:stream.csv', 'docs/../../outside.csv', 'ROUNDS~1.csv',
                                        'rounds.txt', 'logs./r.csv', '', 7])
def test_unsafe_configured_path_writes_nothing(tmp_path, project, configured):
    (project / '.claude').mkdir()
    (project / '.claude' / 'orion.json').write_text(json.dumps({'rounds_log': configured}))
    (project / 'ROUNDS.csv').write_bytes(HEADER.encode())
    r = hook(tmp_path, project, fix_paths(post('abad1'), tmp_path))
    assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')
    assert (project / 'ROUNDS.csv').read_bytes() == HEADER.encode()
    assert not (tmp_path / 'outside.csv').exists()
    # Review 2026-11-21 (M05): no other csv may appear anywhere in the project, e.g. "logs./r.csv" -> logs\r.csv.
    assert sorted(p.name for p in project.rglob('*.csv')) == ['ROUNDS.csv']


def test_cli_on_a_log_without_agent_column_fails_cleanly(tmp_path, project):
    """Review 2026-11-21 (M26): a header without `agent` is refused with a how-to-fix, never a traceback."""
    log = project / 'ROUNDS.csv'
    log.write_bytes(b'date,stage,round,role,verdict\n2026-11-21,s,1,reviewer,\n')
    before = log.read_bytes()
    rc, out, err = cli(tmp_path, project, 'a1234567890', '--verdict', 'approved')
    assert rc == 1
    assert 'Traceback' not in err and 'agent' in err.lower()
    assert log.read_bytes() == before


def test_link_out_of_the_project_writes_nothing(tmp_path, project):
    outside = tmp_path / 'outside'
    outside.mkdir()
    target = outside / 'ROUNDS.csv'
    target.write_bytes(HEADER.encode())
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    link = project / 'docs'
    if sys.platform == 'win32':
        made = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(outside)], capture_output=True).returncode == 0
    else:
        link.symlink_to(outside, target_is_directory=True)
        made = True
    if not made:
        pytest.skip('cannot create a junction here')
    try:
        hook(tmp_path, project, fix_paths(post('ajunc1'), tmp_path))
        assert hashlib.sha256(target.read_bytes()).hexdigest() == digest
    finally:
        os.rmdir(link) if sys.platform == 'win32' else link.unlink()  # remove the link only, never its target


def test_hardlinked_log_is_left_alone(tmp_path, project):
    other = tmp_path / 'other.csv'
    other.write_bytes(HEADER.encode())
    os.link(other, project / 'ROUNDS.csv')
    hook(tmp_path, project, fix_paths(post('ahard1'), tmp_path))
    assert other.read_bytes() == HEADER.encode()


def test_rows_follow_the_existing_header_and_keep_old_rows(tmp_path, project):
    old_header = 'date,stage,round,role,agent,tokens\r\n'
    old = old_header + '2026-11-01,"a, b",1,worker,a0000,5\r\n2026-11-02,x,2,reviewer,a0001,6'
    (project / 'ROUNDS.csv').write_bytes(old.encode())
    write_transcript(tmp_path, 'ahead1')
    hook(tmp_path, project, fix_paths(post('ahead1'), tmp_path))
    data = (project / 'ROUNDS.csv').read_bytes().decode()
    assert data.startswith(old + '\r\n')
    assert data.endswith(',ahead1,' + NATIVE_TOKENS + '\r\n')


def test_log_without_agent_column_is_left_alone(tmp_path, project):
    (project / 'ROUNDS.csv').write_bytes(b'date,stage\n2026-11-01,x\n')
    hook(tmp_path, project, fix_paths(post('anoag1'), tmp_path))
    assert (project / 'ROUNDS.csv').read_bytes() == b'date,stage\n2026-11-01,x\n'


@pytest.mark.parametrize('raw', ['', 'not json', '[]', '{"hook_event_name": "PostToolUse", "tool_name": "Agent"}',
                                 '{"hook_event_name": "PostToolUse", "tool_name": "Agent", "tool_response": '
                                 '{"status": "completed", "agentId": "../../evil"}}'])
def test_bad_input_exits_zero_silently(tmp_path, project, raw):
    r = hook(tmp_path, project, None, raw=raw)
    assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')
    assert not (project / 'ROUNDS.csv').exists()


def test_concurrent_hooks_write_each_agent_once(tmp_path, project):
    ids = [f'acon{i}' for i in range(10)]
    for agent_id in ids:
        write_transcript(tmp_path, agent_id)
    env = env_for(tmp_path, project)
    payloads = [fix_paths(post(a), tmp_path) for a in ids] + [fix_paths(post(ids[0]), tmp_path)] * 4
    procs = [subprocess.Popen([sys.executable, '-I', str(HOOK)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env) for _ in payloads]
    for proc, payload in zip(procs, payloads):
        proc.stdin.write(json.dumps(payload).encode())
        proc.stdin.close()
    for proc in procs:
        assert proc.wait(timeout=60) == 0
    data = (project / 'ROUNDS.csv').read_bytes().decode()
    assert data.count(HEADER) == 1
    assert sorted(r['agent'] for r in rows(project / 'ROUNDS.csv')) == sorted(ids)
    assert not (project / 'ROUNDS.csv.lock').exists()


# ---- CLI ----

BASE_ROWS = ('2026-11-20,s1,1,worker,sonnet,medium,delivered,,,,,100,1.0,,"note, with comma",a0000,4,\n'
             '2026-11-20,s1,1,reviewer,sonnet,medium,,,,,,200,2.0,,,abbbb,5,\n'
             '2026-11-21,s2,1,worker,opus,high,approved,0,0,0,"""quoted"" ok",300,3.0,0,Ωmega ü,acccc,6,3/0\n')


@pytest.fixture
def seeded(project):
    (project / 'ROUNDS.csv').write_bytes((HEADER + BASE_ROWS).encode('utf-8'))
    return project


def records(project):
    return (project / 'ROUNDS.csv').read_bytes().split(b'\n')


def test_cli_sets_fields_and_keeps_other_rows_byte_identical(tmp_path, seeded):
    before = records(seeded)
    rc, out, err = cli(tmp_path, seeded, 'abbbb', '--stage', 'stage 2', '--round', '1', '--level', 'high',
                       '--verdict', 'approved-with-minors', '--blocking', '0', '--major', '0', '--minor', '2',
                       '--red-green', 'B1 green, B2 green', '--note', 'naïve résumé, Zürich «ok» 日本', '--mutants', '12/1',
                       '--role', 'reviewer')
    assert rc == 0, err
    after = records(seeded)
    assert len(after) == len(before)
    assert [a for i, a in enumerate(after) if i != 2] == [b for i, b in enumerate(before) if i != 2]
    row = rows(seeded / 'ROUNDS.csv')[1]
    assert row['verdict'] == 'approved-with-minors' and row['level'] == 'high' and row['minor'] == '2'
    assert row['note'] == 'naïve résumé, Zürich «ok» 日本' and row['red_green'] == 'B1 green, B2 green'
    assert row['mutants'] == '12/1' and row['tokens'] == '200' and row['stage'] == 'stage 2'
    assert not list(seeded.glob('*.tmp')) and not (seeded / 'ROUNDS.csv.lock').exists()


def test_cli_set_defects(tmp_path, seeded):
    before = records(seeded)
    rc, _, err = cli(tmp_path, seeded, '--set-defects', 'acccc', '2')
    assert rc == 0, err
    after = records(seeded)
    assert after[:3] == before[:3] and after[4:] == before[4:]
    assert rows(seeded / 'ROUNDS.csv')[2]['defects_after_approval'] == '2'
    assert rows(seeded / 'ROUNDS.csv')[2]['red_green'] == '"quoted" ok'


def test_cli_rejects_unknown_id(tmp_path, seeded):
    before = (seeded / 'ROUNDS.csv').read_bytes()
    rc, _, err = cli(tmp_path, seeded, 'azzzz', '--verdict', 'approved')
    assert rc == 1 and "no row with agent id 'azzzz'" in err
    assert (seeded / 'ROUNDS.csv').read_bytes() == before


@pytest.mark.parametrize('args,hint', [
    (['--level', 'critical'], 'use one of low, medium, high'),
    (['--verdict', 'ok'], 'use one of delivered, approved, approved-with-minors, rejected, stopped'),
    (['--role', 'boss'], 'use one of orchestrator, reviewer, user, visual-reviewer, worker'),
    (['--blocking', '-1'], 'use a whole number'),
    (['--major', 'two'], 'use a whole number'),
    (['--round', '1.5'], 'use a whole number'),
    (['--mutants', '12'], 'use detected/survivors'),
    (['--note', '=HYPERLINK("x")'], 'do not start with = + - or @'),
    (['--note', 'line1\nline2'], 'write it on one line'),
    (['--note', 'x' * 501], 'keep it to 500'),
    (['--stage', '  '], 'is empty'),
    ([], 'nothing to set'),
    (['--verd', 'approved'], 'unrecognized arguments'),
])
def test_cli_validates_values(tmp_path, seeded, args, hint):
    before = (seeded / 'ROUNDS.csv').read_bytes()
    rc, _, err = cli(tmp_path, seeded, 'abbbb', *args)
    assert rc == 2 and hint in err
    assert (seeded / 'ROUNDS.csv').read_bytes() == before


@pytest.mark.parametrize('agent_id', ['../x', 'a b', '', 'a' * 65])
def test_cli_rejects_malformed_id(tmp_path, seeded, agent_id):
    rc, _, err = cli(tmp_path, seeded, agent_id, '--verdict', 'approved')
    assert rc == 2 and 'agent id' in err


def test_cli_set_defects_usage(tmp_path, seeded):
    rc, _, err = cli(tmp_path, seeded, '--set-defects', 'acccc')
    assert rc == 2 and 'usage: orion-round --set-defects' in err


def test_cli_without_log_explains(tmp_path, project):
    rc, _, err = cli(tmp_path, project, 'a0000', '--verdict', 'approved')
    assert rc == 1 and 'no rounds log' in err
    assert not (project / 'ROUNDS.csv').exists()


def test_cli_uses_configured_log_and_cwd(tmp_path, project):
    (project / '.claude').mkdir()
    (project / '.claude' / 'orion.json').write_text(json.dumps({'rounds_log': 'docs/R.csv'}))
    (project / 'docs').mkdir()
    (project / 'docs' / 'R.csv').write_bytes((HEADER + BASE_ROWS).encode())
    env = {k: v for k, v in env_for(tmp_path, project).items() if k != 'CLAUDE_PROJECT_DIR'}
    r = subprocess.run([sys.executable, '-I', str(CLI), 'a0000', '--verdict', 'approved'], capture_output=True,
                       env=env, cwd=project, timeout=60)
    assert r.returncode == 0, r.stderr
    assert rows(project / 'docs' / 'R.csv')[0]['verdict'] == 'approved'


def test_cli_and_hooks_race_without_losing_rows(tmp_path, seeded):
    env = env_for(tmp_path, seeded)
    ids = [f'arace{i}' for i in range(6)]
    procs = []
    for i, agent_id in enumerate(ids):
        p = subprocess.Popen([sys.executable, '-I', str(HOOK)], stdin=subprocess.PIPE, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p.stdin.write(json.dumps(fix_paths(post(agent_id), tmp_path)).encode())
        p.stdin.close()
        procs.append(p)
        procs.append(subprocess.Popen([sys.executable, '-I', str(CLI), 'abbbb', '--minor', str(i)], env=env,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE))
    assert all(p.wait(timeout=60) == 0 for p in procs)
    agents = [r['agent'] for r in rows(seeded / 'ROUNDS.csv')]
    assert agents[:3] == ['a0000', 'abbbb', 'acccc'] and sorted(agents[3:]) == sorted(ids)


@pytest.mark.skipif(sys.platform != 'win32', reason='the .cmd shim is for Windows')
def test_cmd_shim_runs_the_cli(tmp_path, seeded):
    env = env_for(tmp_path, seeded)
    env['PATH'] = str(Path(sys.executable).parent) + os.pathsep + env['PATH']
    r = subprocess.run(['cmd', '/c', str(PLUGIN / 'bin' / 'orion-round.cmd'), 'abbbb', '--verdict', 'rejected'],
                       capture_output=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    assert rows(seeded / 'ROUNDS.csv')[1]['verdict'] == 'rejected'


@pytest.mark.skipif(shutil.which('sh') is None, reason='no POSIX shell')
def test_sh_shim_runs_the_cli(tmp_path, seeded):
    env = env_for(tmp_path, seeded)
    env['PATH'] = str(Path(sys.executable).parent) + os.pathsep + env['PATH']
    r = subprocess.run([shutil.which('sh'), str(PLUGIN / 'bin' / 'orion-round'), 'abbbb', '--level', 'low'],
                       capture_output=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    assert rows(seeded / 'ROUNDS.csv')[1]['level'] == 'low'


def test_hooks_json_wires_the_rounds_log():
    hooks = json.loads((PLUGIN / 'hooks' / 'hooks.json').read_text(encoding='utf-8'))['hooks']
    post_cmds = [h['command'] for m in hooks['PostToolUse'] if 'Agent' in m['matcher'] for h in m['hooks']]
    stop_cmds = [h['command'] for m in hooks['SubagentStop'] for h in m['hooks']]
    assert any('rounds_log.py' in c for c in post_cmds) and any('rounds_log.py' in c for c in stop_cmds)


# ---- Round 1: regressions of the reviewer's findings and one test per surviving mutant branch ----
# Guards: a CLI update never drops or merges other rows; broken quotes refuse CLI and hook; tokens follow totalTokens
# (foreground native, background last request); a bad byte or a missing transcript never loses a background row;
# the lock is exclusive; device names, folders, malformed ids, unsafe models and numbers are refused; other statuses
# write nothing; a stop reads only its own transcript; the CLI keeps a missing final newline and extra cells,
# refuses a missing column, non-ASCII digits and formula or invisible variants, and explains a log open elsewhere;
# the reminder reports a setting the writer refuses.

def pending(tmp_path):
    return tmp_path / 'home' / '.claude' / 'state' / 'orion-rounds-pending'


def test_cli_stray_quotes_keep_the_other_rows(tmp_path, project):
    rows_text = ('2026-11-01,s,1,worker,,,,,,,,,,,5" screen,idA,,\n'
                 '2026-11-02,s,1,reviewer,,,,,,,,,,,ok,idB,,\n'
                 '2026-11-03,s,1,worker,,,,,,,,,,,7" screen,idC,,\n')
    (project / 'ROUNDS.csv').write_bytes((HEADER + rows_text).encode())
    rc, _, err = cli(tmp_path, project, 'idA', '--verdict', 'approved')
    after = (project / 'ROUNDS.csv').read_bytes().decode()
    assert 'idB' in after and 'idC' in after, 'ROWS LOST AFTER CLI UPDATE'
    assert rc == 0, err
    assert after.split('\n')[2:] == (HEADER + rows_text).split('\n')[2:]
    assert [r['agent'] for r in rows(project / 'ROUNDS.csv')] == ['idA', 'idB', 'idC']
    assert rows(project / 'ROUNDS.csv')[0]['note'] == '5" screen'


@pytest.mark.parametrize('bad_row', ['2026-11-01,s,1,worker,,,,,,,,,,,"open note,idA,,\n',
                                     '2026-11-01,s,1,worker,,,,,,,,,,,"q"x,idA,,\n'])
def test_broken_quotes_refuse_cli_and_hook(tmp_path, project, bad_row):
    original = (HEADER + '2026-11-01,s,1,worker,,,,,,,,,,,ok,idZ,,\n' + bad_row).encode()
    (project / 'ROUNDS.csv').write_bytes(original)
    rc, _, err = cli(tmp_path, project, 'idZ', '--verdict', 'approved')
    assert rc == 1 and 'quote' in err
    hook(tmp_path, project, fix_paths(post('aquote1'), tmp_path))
    assert (project / 'ROUNDS.csv').read_bytes() == original


def test_foreground_tokens_are_native_total_tokens(tmp_path, project):
    write_transcript(tmp_path, 'atok1')
    hook(tmp_path, project, fix_paths(post('atok1'), tmp_path))
    assert rows(project / 'ROUNDS.csv')[0]['tokens'] == NATIVE_TOKENS, 'TOKENS NOT TOTALTOKENS'


def test_background_tokens_are_the_last_request(tmp_path, project):
    hook(tmp_path, project, fix_paths(post('atok2', status='async_launched'), tmp_path))
    write_transcript(tmp_path, 'atok2')
    hook(tmp_path, project, stop(tmp_path, 'atok2'))
    assert rows(project / 'ROUNDS.csv')[0]['tokens'] == LAST_REQUEST_TOKENS, 'TOKENS NOT LAST REQUEST'


def test_background_transcript_with_a_bad_byte_still_writes_the_row(tmp_path, project):
    hook(tmp_path, project, fix_paths(post('abyte1', status='async_launched'), tmp_path))
    path = write_transcript(tmp_path, 'abyte1')
    path.write_bytes(path.read_bytes() + b'{"type":"user","message":{"content":"\xff"}}\n')
    hook(tmp_path, project, stop(tmp_path, 'abyte1'))
    log = project / 'ROUNDS.csv'
    assert log.exists() and [r['agent'] for r in rows(log)] == ['abyte1'], 'BAD BYTE LOST THE ROW'
    assert rows(log)[0]['tokens'] == LAST_REQUEST_TOKENS
    assert not list(pending(tmp_path).iterdir())


def test_background_missing_transcript_writes_the_row_with_empty_fields(tmp_path, project):
    hook(tmp_path, project, fix_paths(post('anotr1', status='async_launched'), tmp_path))
    hook(tmp_path, project, stop(tmp_path, 'anotr1'))
    (row,) = rows(project / 'ROUNDS.csv')
    assert (row['agent'], row['tokens'], row['tool_uses'], row['model']) == ('anotr1', '', '', 'claude-sonnet-x')


def test_cli_log_that_is_a_folder_is_refused(tmp_path, project):
    (project / 'ROUNDS.csv').mkdir()
    rc, _, err = cli(tmp_path, project, 'a0000', '--verdict', 'approved')
    assert rc == 1 and 'is not a regular file' in err


def test_lock_is_exclusive(tmp_path, seeded):
    """A held lock (a fresh lock file) keeps both the hook and the CLI out until it is released or goes stale."""
    before = (seeded / 'ROUNDS.csv').read_bytes()
    (seeded / 'ROUNDS.csv.lock').write_bytes(b'')
    proc = subprocess.Popen([sys.executable, '-I', str(HOOK)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env_for(tmp_path, seeded))
    proc.stdin.write(json.dumps(fix_paths(post('alock1'), tmp_path)).encode())
    proc.stdin.close()
    rc, _, err = cli(tmp_path, seeded, 'abbbb', '--verdict', 'approved')
    assert proc.wait(timeout=60) == 0
    assert rc == 1 and 'held by another process' in err
    assert (seeded / 'ROUNDS.csv').read_bytes() == before
    assert (seeded / 'ROUNDS.csv.lock').exists()


def test_background_single_timestamp_leaves_minutes_empty(tmp_path, project):
    hook(tmp_path, project, fix_paths(post('aone1', status='async_launched'), tmp_path))
    write_transcript(tmp_path, 'aone1', [{'type': 'assistant', 'timestamp': '2026-11-21T10:00:00Z',
                                          'message': {'id': 'm1', 'usage': usage(1, 2, 3, 4), 'content': []}}])
    hook(tmp_path, project, stop(tmp_path, 'aone1'))
    (row,) = rows(project / 'ROUNDS.csv')
    assert row['duration_min'] == '' and row['tokens'] == '10'


@pytest.mark.parametrize('status', ['remote_launched', 'something-new', None])
def test_other_statuses_write_nothing(tmp_path, project, status):
    payload = fix_paths(post('aremo1'), tmp_path)
    payload['tool_response']['status'] = status
    hook(tmp_path, project, payload)
    assert not (project / 'ROUNDS.csv').exists()
    assert not pending(tmp_path).exists()


def test_launch_alone_writes_no_row_until_stop(tmp_path, project):
    hook(tmp_path, project, fix_paths(post('alaun1', status='async_launched', totalTokens=5,
                                           totalDurationMs=60000, totalToolUseCount=1), tmp_path))
    assert not (project / 'ROUNDS.csv').exists()
    assert (pending(tmp_path) / 'alaun1.json').is_file()


def test_stop_reads_only_its_own_transcript(tmp_path, project):
    hook(tmp_path, project, fix_paths(post('aown1', status='async_launched'), tmp_path))
    write_transcript(tmp_path, 'aother1')
    payload = stop(tmp_path, 'aown1')
    payload['agent_transcript_path'] = str(tmp_path / 'sessions' / SESSION / 'subagents' / 'agent-aother1.jsonl')
    hook(tmp_path, project, payload)
    (row,) = rows(project / 'ROUNDS.csv')
    assert (row['agent'], row['tokens'], row['tool_uses']) == ('aown1', '', '')


@pytest.mark.parametrize('model', ['=cmd|x', '+1', 'a b', 'x' * 101])
def test_unsafe_model_is_left_empty(tmp_path, project, model):
    hook(tmp_path, project, fix_paths(post('amodl1', resolvedModel=model), tmp_path))
    assert rows(project / 'ROUNDS.csv')[0]['model'] == ''


def test_negative_boolean_or_text_numbers_are_left_empty(tmp_path, project):
    hook(tmp_path, project, fix_paths(post('anum1', totalDurationMs=-5, totalToolUseCount=True, totalTokens='9'),
                                      tmp_path))
    (row,) = rows(project / 'ROUNDS.csv')
    assert (row['duration_min'], row['tool_uses'], row['tokens']) == ('', '', '')


def test_stop_of_an_untracked_type_writes_nothing(tmp_path, project):
    pending(tmp_path).mkdir(parents=True)
    (pending(tmp_path) / 'aexpl1.json').write_text(json.dumps({'model': 'm', 'agent_type': 'Explore'}))
    write_transcript(tmp_path, 'aexpl1')
    hook(tmp_path, project, stop(tmp_path, 'aexpl1', agent_type='Explore'))
    assert not (project / 'ROUNDS.csv').exists()


@pytest.mark.parametrize('status', ['completed', 'async_launched'])
def test_malformed_agent_id_with_a_tracked_type_writes_nothing(tmp_path, project, status):
    for bad in ('../../evil', 'a\nb', 'a' * 65):
        hook(tmp_path, project, fix_paths(post(bad, status=status), tmp_path))
    assert not (project / 'ROUNDS.csv').exists()
    assert not pending(tmp_path).exists()
    assert not list(tmp_path.rglob('evil*'))


@pytest.mark.parametrize('configured', ['NUL.csv', 'CON.csv', 'docs/AUX.csv', 'COM1.csv', 'lpt9.csv', 'conin$.csv',
                                        'nul.x.csv'])
def test_windows_device_names_are_refused(tmp_path, project, configured):
    (project / '.claude').mkdir()
    (project / '.claude' / 'orion.json').write_text(json.dumps({'rounds_log': configured}))
    hook(tmp_path, project, fix_paths(post('adev1'), tmp_path))
    assert sorted(p.name for p in project.rglob('*') if p.is_file()) == ['orion.json']


def test_cli_missing_column_is_refused(tmp_path, project):
    original = b'date,stage,agent\n2026-11-01,s,a0000\n'
    (project / 'ROUNDS.csv').write_bytes(original)
    rc, _, err = cli(tmp_path, project, 'a0000', '--mutants', '3/0')
    assert rc == 1 and 'no column mutants' in err
    assert (project / 'ROUNDS.csv').read_bytes() == original


def test_cli_last_row_without_final_newline_stays_without_it(tmp_path, project):
    (project / 'ROUNDS.csv').write_bytes((HEADER + BASE_ROWS + '2026-11-21,s3,1,worker,,,,,,,,,,,,alast,,').encode())
    rc, _, err = cli(tmp_path, project, 'alast', '--level', 'low')
    assert rc == 0, err
    assert (project / 'ROUNDS.csv').read_bytes().decode() == (
        HEADER + BASE_ROWS + '2026-11-21,s3,1,worker,,low,,,,,,,,,,alast,,')


def test_cli_keeps_cells_beyond_the_header(tmp_path, project):
    (project / 'ROUNDS.csv').write_bytes(b'date,agent,note\n2026-11-01,aext1,n,extra1,extra2\n')
    rc, _, err = cli(tmp_path, project, 'aext1', '--note', 'new')
    assert rc == 0, err
    assert (project / 'ROUNDS.csv').read_bytes() == b'date,agent,note\n2026-11-01,aext1,new,extra1,extra2\n'


@pytest.mark.parametrize('args', [['--mutants', '٣/٠'], ['--blocking', '٣'], ['--round', '１']])
def test_cli_accepts_only_ascii_digits(tmp_path, seeded, args):
    before = (seeded / 'ROUNDS.csv').read_bytes()
    rc, _, err = cli(tmp_path, seeded, 'abbbb', *args)
    assert rc == 2 and 'written with 0-9' in err
    assert (seeded / 'ROUNDS.csv').read_bytes() == before


@pytest.mark.parametrize('note', ['　=HYPERLINK("x")', ' =1+1', '＝1+1', '​=1+1', '−1', 'a b'])
def test_cli_refuses_formula_and_invisible_variants(tmp_path, seeded, note):
    before = (seeded / 'ROUNDS.csv').read_bytes()
    rc, _, _ = cli(tmp_path, seeded, 'abbbb', '--note', note)
    assert rc == 2
    assert (seeded / 'ROUNDS.csv').read_bytes() == before


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows sharing modes')
def test_cli_log_open_in_another_program_says_how_to_fix(tmp_path, seeded):
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    before = (seeded / 'ROUNDS.csv').read_bytes()
    handle = k32.CreateFileW(str(seeded / 'ROUNDS.csv'), 0x80000000, 0, None, 3, 0x80, None)  # read, no sharing
    try:
        rc, _, err = cli(tmp_path, seeded, 'abbbb', '--verdict', 'approved')
    finally:
        k32.CloseHandle(handle)
    assert rc == 1 and 'close the file in Excel or another program and rerun' in err
    assert (seeded / 'ROUNDS.csv').read_bytes() == before
    assert not list(seeded.glob('*.tmp')) and not (seeded / 'ROUNDS.csv.lock').exists()


@pytest.mark.parametrize('bad', [{'rounds_log': 7}, {'rounds_log': '../outside.csv'}, {'rounds_log': 'NUL.csv'}])
def test_reminder_reports_a_setting_the_writer_refuses(tmp_path, project, bad):
    (project / 'ROUNDS.csv').write_bytes((HEADER + BASE_ROWS).encode())
    (project / '.claude').mkdir()
    (project / '.claude' / 'orion.json').write_text(json.dumps(bad))
    reminder = HOOK.parent / 'rounds_reminder.py'
    sessions = tmp_path / 'sessions'
    sessions.mkdir(exist_ok=True)
    r = subprocess.run([sys.executable, '-I', str(reminder)], input=json.dumps({'transcript_path': str(
        sessions / 's1.jsonl')}), capture_output=True, text=True, env=env_for(tmp_path, project), timeout=60)
    assert r.returncode == 0 and r.stdout.startswith('Rounds log: no rows are being written:')


def test_cli_through_a_symlinked_log_updates_the_target_and_keeps_the_link(tmp_path, project):
    (project / 'real').mkdir()
    (project / 'docs').mkdir()
    target = project / 'real' / 'R.csv'
    target.write_bytes((HEADER + BASE_ROWS).encode())
    try:
        os.symlink(target, project / 'docs' / 'ROUNDS.csv')
    except OSError:
        pytest.skip('no privilege to create a file symlink here')
    rc, _, err = cli(tmp_path, project, 'abbbb', '--verdict', 'approved')
    assert rc == 0, err
    assert os.path.islink(project / 'docs' / 'ROUNDS.csv')
    assert rows(target)[1]['verdict'] == 'approved'


def test_hook_and_cli_share_one_lock_through_a_junction(tmp_path, project):
    """docs is a junction (or symlink) to an in-project folder: both writers resolve to the same canonical log."""
    real = project / 'real'
    real.mkdir()
    (real / 'ROUNDS.csv').write_bytes((HEADER + BASE_ROWS).encode())
    link = project / 'docs'
    if sys.platform == 'win32':
        if subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(real)], capture_output=True).returncode:
            pytest.skip('cannot create a junction here')
    else:
        link.symlink_to(real, target_is_directory=True)
    try:
        (real / 'ROUNDS.csv.lock').write_bytes(b'')  # held on the canonical path
        rc, _, err = cli(tmp_path, project, 'abbbb', '--verdict', 'approved')
        assert rc == 1 and 'held by another process' in err
        (real / 'ROUNDS.csv.lock').unlink()
        hook(tmp_path, project, fix_paths(post('ajlink1'), tmp_path))
        assert rows(real / 'ROUNDS.csv')[-1]['agent'] == 'ajlink1'
    finally:
        os.rmdir(link) if sys.platform == 'win32' else link.unlink()  # remove the link only, never its target


# --- Resumed agents: the row follows the agent's last stop (updated in place, judgment fields untouched) --------

def long_transcript(tmp_path, agent_id, tokens, end, tools=6):
    """A longer run of the same agent: first stamp 10:00, last stamp `end`, final request of `tokens`."""
    entries = [{'type': 'user', 'timestamp': '2026-11-21T10:00:00Z', 'message': {'content': 'go'}}]
    entries += [{'type': 'assistant', 'timestamp': '2026-11-21T10:01:00Z', 'requestId': f'r{i}',
                 'message': {'id': f'm{i}', 'model': 'claude-sonnet-x', 'usage': usage(10, 5, 1000, 200),
                             'content': [{'type': 'tool_use', 'id': f't{i}', 'name': 'Read'}]}} for i in range(tools)]
    entries.append({'type': 'assistant', 'timestamp': end, 'requestId': 'rz',
                    'message': {'id': 'mz', 'model': 'claude-sonnet-x', 'usage': usage(1, 9, tokens - 10, 0),
                                'content': [{'type': 'text', 'text': 'done'}]}})
    return write_transcript(tmp_path, agent_id, entries)


def start_run(tmp_path, project, agent_id, minutes_ago, agent_type='orion:software-engineer'):
    """SubagentStart of a (resumed) run that began `minutes_ago` minutes ago (the hook's state file is back-dated)."""
    payload = {'hook_event_name': 'SubagentStart', 'session_id': SESSION, 'agent_id': agent_id,
               'agent_type': agent_type, 'transcript_path': str(tmp_path / 'sessions' / f'{SESSION}.jsonl')}
    r = hook(tmp_path, project, payload)
    assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')
    state = runs_dir(tmp_path) / f'{agent_id}.json'
    if state.exists():
        state.write_text(json.dumps({'start': time.time() - minutes_ago * 60}), encoding='utf-8')


def runs_dir(tmp_path):
    return tmp_path / 'home' / '.claude' / 'state' / 'orion-rounds-runs'


def start_background(tmp_path, project, agent_id):
    hook(tmp_path, project, fix_paths(post(agent_id, status='async_launched', resolvedModel='claude-opus-x'), tmp_path))


def test_resumed_background_agent_updates_its_row_in_place(tmp_path, project):
    start_background(tmp_path, project, 'ares1')
    write_transcript(tmp_path, 'ares1')
    hook(tmp_path, project, stop(tmp_path, 'ares1'))
    long_transcript(tmp_path, 'ares1', tokens=200000, end='2026-11-21T12:16:00Z')
    r = hook(tmp_path, project, stop(tmp_path, 'ares1'))
    assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')
    (row,) = rows(project / 'ROUNDS.csv')
    assert row['tokens'] == '200000', 'FROZEN ROW: tokens'
    assert row['duration_min'] == '13.0', 'no SubagentStart for the resumed run: minutes stay, never the span'
    assert row['tool_uses'] == '6', 'FROZEN ROW: tool uses'
    assert (row['stage'], row['round'], row['verdict'], row['note']) == ('', '', '', '')
    assert row['model'] == 'claude-opus-x' and row['agent'] == 'ares1'


def test_resumed_foreground_agent_updates_its_row_at_its_next_stop(tmp_path, project):
    write_transcript(tmp_path, 'ares2')
    hook(tmp_path, project, fix_paths(post('ares2'), tmp_path))
    assert rows(project / 'ROUNDS.csv')[0]['tokens'] == NATIVE_TOKENS
    long_transcript(tmp_path, 'ares2', tokens=90000, end='2026-11-21T11:00:00Z')
    start_run(tmp_path, project, 'ares2', minutes_ago=60)
    hook(tmp_path, project, stop(tmp_path, 'ares2'))
    (row,) = rows(project / 'ROUNDS.csv')
    assert (row['tokens'], row['duration_min'], row['tool_uses']) == ('90000', '72.6', '6'), 'FROZEN ROW: foreground'


def test_second_completed_result_updates_the_row_and_never_lowers_totals(tmp_path, project):
    hook(tmp_path, project, post('ares3', totalTokens=100000, totalDurationMs=600000, totalToolUseCount=9))
    hook(tmp_path, project, post('ares3', totalTokens=120000, totalDurationMs=300000, totalToolUseCount=4))
    (row,) = rows(project / 'ROUNDS.csv')
    assert row['tokens'] == '120000', 'FROZEN ROW: completed tokens'
    assert (row['duration_min'], row['tool_uses']) == ('10.0', '9')


def test_update_keeps_other_records_byte_identical(tmp_path, project):
    log = project / 'ROUNDS.csv'
    first = '2026-11-01,s,1,worker,,,,,,,,,,,5" screen,idA,,extra\n'
    last = '2026-11-03,s,1,worker,,,,,,,,,,,7" screen,idC,,\n'
    log.write_bytes((HEADER + first + '2026-11-02,,,worker,m,,,,,,,10,1.0,,,ares4,2,\n' + last).encode('utf-8'))
    start_background(tmp_path, project, 'ares4')
    long_transcript(tmp_path, 'ares4', tokens=77000, end='2026-11-21T10:30:00Z')
    start_run(tmp_path, project, 'ares4', minutes_ago=30)
    hook(tmp_path, project, stop(tmp_path, 'ares4'))
    text = log.read_bytes().decode('utf-8')
    assert text.startswith(HEADER + first) and text.endswith(last), 'OTHER RECORDS CHANGED'
    updated = rows(log)[1]
    assert (updated['tokens'], updated['duration_min'], updated['model']) == ('77000', '31.0', 'm')
    assert not list(project.glob('*.tmp')) and not list(project.glob('*.lock'))


def test_stop_without_pending_and_without_a_row_still_writes_nothing(tmp_path, project):
    (project / 'ROUNDS.csv').write_text(HEADER, encoding='utf-8')
    write_transcript(tmp_path, 'ares5')
    hook(tmp_path, project, stop(tmp_path, 'ares5'))
    assert rows(project / 'ROUNDS.csv') == []


def test_stop_update_of_an_untracked_type_changes_nothing(tmp_path, project):
    write_transcript(tmp_path, 'ares6')
    hook(tmp_path, project, fix_paths(post('ares6'), tmp_path))
    before = (project / 'ROUNDS.csv').read_bytes()
    long_transcript(tmp_path, 'ares6', tokens=90000, end='2026-11-21T11:00:00Z')
    hook(tmp_path, project, stop(tmp_path, 'ares6', agent_type='Explore'))
    assert (project / 'ROUNDS.csv').read_bytes() == before


# --- Context alarm: a hand-back over the threshold is announced to the orchestrator --------------------------------

def alarm_text(result):
    out = json.loads(result.stdout.decode('utf-8'))
    assert set(out) == {'hookSpecificOutput'} and out['hookSpecificOutput']['hookEventName'] == 'PostToolUse'
    return out['hookSpecificOutput']['additionalContext']


def test_foreground_handback_over_the_threshold_alarms_the_orchestrator(tmp_path, project):
    r = hook(tmp_path, project, post('aalr1', totalTokens=300000))
    assert (r.returncode, r.stderr) == (0, b'')
    text = alarm_text(r)
    assert 'aalr1' in text and '300000' in text and '250000' in text
    assert 'fresh' in text and 'clean point' in text
    assert rows(project / 'ROUNDS.csv')[0]['tokens'] == '300000'


def test_hand_back_at_or_below_the_threshold_is_silent(tmp_path, project):
    for agent_id, tokens in (('aalr2', 250000), ('aalr3', 1000)):
        r = hook(tmp_path, project, post(agent_id, totalTokens=tokens))
        assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')


def test_threshold_comes_from_orion_json_and_bad_values_fall_back(tmp_path, project):
    (project / '.claude').mkdir()
    settings_file = project / '.claude' / 'orion.json'
    settings_file.write_text(json.dumps({'context_alarm_tokens': 1000}), encoding='utf-8')
    assert '1000' in alarm_text(hook(tmp_path, project, post('aalr4', totalTokens=2000)))
    for n, bad in enumerate(('big', -5, 0, True, 1.5, None)):
        settings_file.write_text(json.dumps({'context_alarm_tokens': bad}), encoding='utf-8')
        assert hook(tmp_path, project, post(f'aalr5x{n}', totalTokens=2000)).stdout == b''
        assert '250000' in alarm_text(hook(tmp_path, project, post(f'aalr6x{n}', totalTokens=300000)))


def test_an_untracked_type_never_alarms(tmp_path, project):
    r = hook(tmp_path, project, post('aalr7', agent_type='Explore', totalTokens=900000))
    assert (r.stdout, r.stderr) == (b'', b'')


def test_background_alarm_is_delivered_once_at_the_next_agent_event_of_the_same_session(tmp_path, project):
    start_background(tmp_path, project, 'aalr8')
    long_transcript(tmp_path, 'aalr8', tokens=520000, end='2026-11-21T12:16:00Z')
    r = hook(tmp_path, project, stop(tmp_path, 'aalr8'))
    assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')  # SubagentStop cannot reach the orchestrator
    other = post('aother', status='async_launched', agent_type='Explore')
    other['session_id'] = 'another-session'
    assert hook(tmp_path, project, other).stdout == b''
    text = alarm_text(hook(tmp_path, project, post('anext', status='async_launched')))
    assert 'aalr8' in text and '520000' in text
    assert hook(tmp_path, project, post('anext2', status='async_launched')).stdout == b''


def test_background_stop_under_the_threshold_leaves_no_alarm(tmp_path, project):
    start_background(tmp_path, project, 'aalr9')
    write_transcript(tmp_path, 'aalr9')
    hook(tmp_path, project, stop(tmp_path, 'aalr9'))
    assert hook(tmp_path, project, post('anext3', status='async_launched')).stdout == b''


def test_unsafe_session_id_never_reaches_a_path(tmp_path, project):
    start_background(tmp_path, project, 'aalr10')
    long_transcript(tmp_path, 'aalr10', tokens=520000, end='2026-11-21T12:16:00Z')
    bad = stop(tmp_path, 'aalr10')
    bad['session_id'] = '../../evil'
    assert hook(tmp_path, project, bad).returncode == 0
    assert not (tmp_path / 'evil.json').exists() and not (tmp_path / 'home' / 'evil.json').exists()
    assert hook(tmp_path, project, post('anext4', status='async_launched')).stdout == b''


def test_updates_of_one_row_race_with_the_cli_and_other_hooks_without_losing_anything(tmp_path, project):
    start_background(tmp_path, project, 'arace9')
    write_transcript(tmp_path, 'arace9')
    hook(tmp_path, project, stop(tmp_path, 'arace9'))
    long_transcript(tmp_path, 'arace9', tokens=88000, end='2026-11-21T11:00:00Z')
    env = env_for(tmp_path, project)
    procs = []
    for i in range(5):
        p = subprocess.Popen([sys.executable, '-I', str(HOOK)], stdin=subprocess.PIPE, env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p.stdin.write(json.dumps(stop(tmp_path, 'arace9')).encode())
        p.stdin.close()
        procs.append(p)
        procs.append(subprocess.Popen([sys.executable, '-I', str(CLI), 'arace9', '--role', 'reviewer'], env=env,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        other = subprocess.Popen([sys.executable, '-I', str(HOOK)], stdin=subprocess.PIPE, env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        other.stdin.write(json.dumps(fix_paths(post(f'aracex{i}'), tmp_path)).encode())
        other.stdin.close()
        procs.append(other)
    for n, p in enumerate(procs):
        _, err = p.communicate(timeout=60)
        assert p.returncode == 0, f'process {n} {p.args[2:]} exited {p.returncode}: {err.decode("utf-8", "replace")}'
    data = rows(project / 'ROUNDS.csv')
    mine = [r for r in data if r['agent'] == 'arace9']
    assert len(mine) == 1 and mine[0]['tokens'] == '88000' and mine[0]['role'] == 'reviewer'
    assert sorted(r['agent'] for r in data if r['agent'] != 'arace9') == [f'aracex{i}' for i in range(5)]
    assert not (project / 'ROUNDS.csv.lock').exists() and not list(project.glob('*.tmp'))


def test_update_keeps_crlf_and_a_missing_final_newline(tmp_path, project):
    log = project / 'ROUNDS.csv'
    text = (HEADER + '2026-11-02,,,worker,m,,,,,,,10,1.0,,,ares7,2,').replace('\n', '\r\n')
    log.write_bytes(text.encode('utf-8'))
    start_background(tmp_path, project, 'ares7')
    long_transcript(tmp_path, 'ares7', tokens=5000, end='2026-11-21T10:30:00Z')
    hook(tmp_path, project, stop(tmp_path, 'ares7'))
    data = log.read_bytes().decode('utf-8')
    assert data.startswith(HEADER.replace('\n', '\r\n')) and data.endswith(',,ares7,6,') and '\n' not in data[-3:]
    assert rows(log)[0]['tokens'] == '5000'


# --- Correction round: alarm retention, retry on the hook path, short rows, rounding, threshold edge, SendMessage ---

def alarm_files(tmp_path):
    return sorted((tmp_path / 'home' / '.claude' / 'state' / 'orion-context-alarms').glob('*.json'))


def age(path, days):
    stamp = path.stat().st_mtime - days * 86400
    os.utime(path, (stamp, stamp))


def test_stored_alarm_is_kept_for_a_week_and_then_dropped(tmp_path, project):
    for agent_id in ('aold1', 'aold2'):
        start_background(tmp_path, project, agent_id)  # each launch would collect the alarm of the other: launch first
    for agent_id in ('aold1', 'aold2'):
        long_transcript(tmp_path, agent_id, tokens=520000, end='2026-11-21T12:16:00Z')
        hook(tmp_path, project, stop(tmp_path, agent_id))
    young, old = alarm_files(tmp_path)
    age(young, 1)
    age(old, 8)
    text = alarm_text(hook(tmp_path, project, post('anext5', status='async_launched')))
    assert 'aold1' in text and 'aold2' not in text, 'ALARM RETENTION'
    assert alarm_files(tmp_path) == [], 'OLD ALARM LEFT BEHIND'


def test_background_alarm_needs_tokens_above_the_threshold_not_equal(tmp_path, project):
    for agent_id in ('aedge1', 'aedge2'):
        start_background(tmp_path, project, agent_id)
    for agent_id, tokens in (('aedge1', 250000), ('aedge2', 250001)):
        long_transcript(tmp_path, agent_id, tokens=tokens, end='2026-11-21T10:30:00Z')
        hook(tmp_path, project, stop(tmp_path, agent_id))
    text = alarm_text(hook(tmp_path, project, post('anext6', status='async_launched')))
    assert 'aedge2' in text and 'aedge1' not in text, 'ALARM AT THE THRESHOLD'


def test_stop_updates_a_row_shorter_than_the_header(tmp_path, project):
    log = project / 'ROUNDS.csv'
    short = '2026-11-02,,,worker,m,,,,,,,10,1.0,,,ashort'  # 16 cells: no tool_uses, no mutants
    log.write_bytes((HEADER + short + '\n').encode('utf-8'))
    start_background(tmp_path, project, 'ashort')
    long_transcript(tmp_path, 'ashort', tokens=6000, end='2026-11-21T10:30:00Z')
    hook(tmp_path, project, stop(tmp_path, 'ashort'))
    (row,) = rows(log)
    assert (row['tokens'], row['tool_uses'], row['model']) == ('6000', '6', 'm'), 'SHORT ROW NOT UPDATED'


def test_duration_minutes_are_milliseconds_over_60000(tmp_path, project):
    hook(tmp_path, project, post('adur1', totalDurationMs=360000000))
    assert rows(project / 'ROUNDS.csv')[0]['duration_min'] == '6000.0', 'MINUTES NOT MS/60000'


def load_module():
    sys.path.insert(0, str(PLUGIN / 'hooks'))
    try:
        import rounds_log
    finally:
        sys.path.remove(str(PLUGIN / 'hooks'))
    return rounds_log


def test_replace_retries_a_brief_handle_on_the_hook_path_and_gives_up_after_the_limit(tmp_path, monkeypatch):
    mod = load_module()
    target = tmp_path / 'log.csv'
    target.write_text('old', encoding='utf-8')
    real, calls = os.replace, []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) < 3:
            raise PermissionError('handle')
        real(src, dst)

    monkeypatch.setattr(mod.time, 'sleep', lambda s: None)
    monkeypatch.setattr(mod.os, 'replace', flaky)
    mod.write_atomic(target, 'new')
    assert target.read_text(encoding='utf-8') == 'new' and len(calls) == 3, 'NO RETRY'
    calls.clear()
    monkeypatch.setattr(mod.os, 'replace', lambda s, d: (calls.append(s), (_ for _ in ()).throw(PermissionError('x'))))
    with pytest.raises(PermissionError):
        mod.write_atomic(target, 'never')
    assert len(calls) == mod.REPLACE_ATTEMPTS, 'RETRY LIMIT'
    assert target.read_text(encoding='utf-8') == 'new' and not list(tmp_path.glob('*.tmp'))


def send_message(**extra):
    payload = {'hook_event_name': 'PostToolUse', 'tool_name': 'SendMessage', 'session_id': SESSION,
               'tool_input': {'to': 'asend1', 'message': 'fix the findings'}, 'tool_response': {'success': True}}
    payload.update(extra)
    return payload


def test_send_message_delivers_the_queued_alarm_once_and_writes_no_row(tmp_path, project):
    start_background(tmp_path, project, 'asend1')
    long_transcript(tmp_path, 'asend1', tokens=520000, end='2026-11-21T12:16:00Z')
    hook(tmp_path, project, stop(tmp_path, 'asend1'))
    before = (project / 'ROUNDS.csv').read_bytes()
    other = send_message(session_id='another-session')
    assert hook(tmp_path, project, other).stdout == b''
    text = alarm_text(hook(tmp_path, project, send_message()))
    assert 'asend1' in text and '520000' in text, 'NO ALARM ON SENDMESSAGE'
    assert hook(tmp_path, project, send_message()).stdout == b''
    assert (project / 'ROUNDS.csv').read_bytes() == before


def test_send_message_with_an_agent_shaped_response_still_writes_no_row(tmp_path, project):
    lookalike = send_message(tool_response={'status': 'completed', 'agentId': 'afake1', 'totalTokens': 999999,
                                            'agentType': 'orion:software-engineer'})
    r = hook(tmp_path, project, lookalike)
    assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')
    assert not (project / 'ROUNDS.csv').exists()


def test_hooks_json_sends_send_message_to_the_rounds_log_only(tmp_path):
    hooks = json.loads((PLUGIN / 'hooks' / 'hooks.json').read_text(encoding='utf-8'))['hooks']['PostToolUse']
    by_script = {h['command'].split('run-hook.cmd ')[1].split('.py')[0]: m['matcher'] for m in hooks for h in m['hooks']}
    assert 'SendMessage' in by_script['rounds_log'].split('|')
    assert 'SendMessage' not in by_script['usage_log'].split('|')


# --- Round 2: one row per round (a closed round is never overwritten) and active minutes per run ------------------

def raw_records(log):
    return log.read_bytes().decode('utf-8').splitlines(keepends=True)


def first_round_then_resume(tmp_path, project, agent_id, minutes_ago=10):
    """Run 1 (default transcript, 3 tools), rejected in round 0 by the orchestrator, then a resumed run 2."""
    start_background(tmp_path, project, agent_id)
    start_run(tmp_path, project, agent_id, minutes_ago=4)
    write_transcript(tmp_path, agent_id)
    hook(tmp_path, project, stop(tmp_path, agent_id))
    assert cli(tmp_path, project, agent_id, '--stage', 's1', '--round', '0', '--verdict', 'rejected',
               '--blocking', '1', '--major', '2', '--minor', '3', '--note', 'round zero')[0] == 0
    long_transcript(tmp_path, agent_id, tokens=200000, end='2026-11-21T12:16:00Z')
    start_run(tmp_path, project, agent_id, minutes_ago=minutes_ago)
    hook(tmp_path, project, stop(tmp_path, agent_id))


def test_resumed_run_after_a_closed_round_appends_a_new_row_and_keeps_the_old_one_byte_identical(tmp_path, project):
    log = project / 'ROUNDS.csv'
    start_background(tmp_path, project, 'around1')
    write_transcript(tmp_path, 'around1')
    hook(tmp_path, project, stop(tmp_path, 'around1'))
    assert cli(tmp_path, project, 'around1', '--stage', 's1', '--round', '0', '--verdict', 'rejected',
               '--blocking', '1', '--major', '2', '--minor', '3', '--note', 'round zero')[0] == 0
    round_zero = raw_records(log)[1]
    long_transcript(tmp_path, 'around1', tokens=200000, end='2026-11-21T12:16:00Z')
    start_run(tmp_path, project, 'around1', minutes_ago=10)
    hook(tmp_path, project, stop(tmp_path, 'around1'))
    data = rows(log)
    assert len(data) == 2, 'CLOSED ROUND OVERWRITTEN: one row for two rounds'
    assert raw_records(log)[1] == round_zero, 'ROUND ZERO ROW CHANGED'
    second = data[1]
    assert (second['agent'], second['tokens'], second['duration_min'], second['tool_uses']) == (
        'around1', '200000', '10.0', '3')  # tool uses of this run only: 6 in the transcript minus the 3 already logged
    assert (second['stage'], second['round'], second['verdict'], second['note'], second['model'], second['role']) == (
        '', '', '', '', 'claude-opus-x', 'worker')
    # the orchestrator closes round 1: the last row of the id is the default target; round 0 stays intact
    assert cli(tmp_path, project, 'around1', '--round', '1', '--verdict', 'approved', '--blocking', '0')[0] == 0
    after = rows(log)
    assert raw_records(log)[1] == round_zero and after[1]['verdict'] == 'approved' and after[1]['round'] == '1'
    assert (after[0]['verdict'], after[0]['blocking'], after[0]['major']) == ('rejected', '1', '2')


def test_orion_round_picks_the_row_of_the_given_round_or_the_last_one(tmp_path, project):
    first_round_then_resume(tmp_path, project, 'around2')
    log = project / 'ROUNDS.csv'
    assert cli(tmp_path, project, 'around2', '--round', '1', '--verdict', 'approved')[0] == 0
    assert [(r['round'], r['verdict']) for r in rows(log)] == [('0', 'rejected'), ('1', 'approved')]
    assert cli(tmp_path, project, 'around2', '--round', '0', '--note', 'edited zero')[0] == 0
    assert [r['note'] for r in rows(log)] == ['edited zero', '']
    assert cli(tmp_path, project, 'around2', '--note', 'on the last row')[0] == 0
    assert [r['note'] for r in rows(log)] == ['edited zero', 'on the last row']


def test_orion_round_refuses_an_ambiguous_round_and_writes_nothing(tmp_path, project):
    log = project / 'ROUNDS.csv'
    twice = ('2026-11-01,s,1,worker,m,,approved,,,,,10,1.0,,a,aamb1,1,\n'
             '2026-11-02,s,1,worker,m,,approved,,,,,20,2.0,,b,aamb1,2,\n')
    log.write_bytes((HEADER + twice).encode('utf-8'))
    before = log.read_bytes()
    code, out, err = cli(tmp_path, project, 'aamb1', '--round', '1', '--note', 'x')
    assert code == 1 and 'aamb1' in err and 'round 1' in err
    assert log.read_bytes() == before, 'AMBIGUOUS ROUND WROTE'


def test_a_repeated_stop_of_the_same_run_never_adds_a_row(tmp_path, project):
    first_round_then_resume(tmp_path, project, 'around3')
    log = project / 'ROUNDS.csv'
    before = log.read_bytes()
    for _ in range(3):
        hook(tmp_path, project, stop(tmp_path, 'around3'))
    assert log.read_bytes() == before and len(rows(log)) == 2, 'DUPLICATE STOP ADDED A ROW'


def test_resumed_run_without_a_start_event_after_a_closed_round_leaves_minutes_empty(tmp_path, project):
    start_background(tmp_path, project, 'around4')
    write_transcript(tmp_path, 'around4')
    hook(tmp_path, project, stop(tmp_path, 'around4'))
    cli(tmp_path, project, 'around4', '--round', '0', '--verdict', 'rejected')
    long_transcript(tmp_path, 'around4', tokens=150000, end='2026-11-21T12:16:00Z')
    hook(tmp_path, project, stop(tmp_path, 'around4'))
    data = rows(project / 'ROUNDS.csv')
    assert len(data) == 2 and data[1]['duration_min'] == '' and data[1]['tool_uses'] == '3', 'MINUTES ESTIMATED'
    assert data[1]['tokens'] == '150000'


def test_a_completed_result_after_a_closed_round_appends_its_own_row(tmp_path, project):
    hook(tmp_path, project, post('around5', totalTokens=100000, totalDurationMs=600000, totalToolUseCount=9))
    cli(tmp_path, project, 'around5', '--round', '0', '--verdict', 'rejected')
    hook(tmp_path, project, post('around5', totalTokens=130000, totalDurationMs=300000, totalToolUseCount=4))
    data = rows(project / 'ROUNDS.csv')
    assert [(r['tokens'], r['duration_min'], r['tool_uses'], r['verdict']) for r in data] == [
        ('100000', '10.0', '9', 'rejected'), ('130000', '5.0', '4', '')]


def test_minutes_are_the_active_time_of_each_run_not_the_transcript_span(tmp_path, project):
    start_background(tmp_path, project, 'aact1')
    start_run(tmp_path, project, 'aact1', minutes_ago=4)
    write_transcript(tmp_path, 'aact1')  # first and last stamps are 13 minutes apart
    hook(tmp_path, project, stop(tmp_path, 'aact1'))
    assert abs(float(rows(project / 'ROUNDS.csv')[0]['duration_min']) - 4.0) <= 0.5, 'IDLE GAP COUNTED'
    long_transcript(tmp_path, 'aact1', tokens=90000, end='2026-11-21T12:16:00Z')  # a 136-minute span
    start_run(tmp_path, project, 'aact1', minutes_ago=6)
    hook(tmp_path, project, stop(tmp_path, 'aact1'))
    (row,) = rows(project / 'ROUNDS.csv')
    assert abs(float(row['duration_min']) - 10.0) <= 1.0, 'IDLE GAP COUNTED: resumed run'  # hook speed adds seconds
    assert not runs_dir(tmp_path).exists() or not list(runs_dir(tmp_path).iterdir())


def test_subagent_start_records_only_tracked_agents_with_safe_ids(tmp_path, project):
    base = {'hook_event_name': 'SubagentStart', 'session_id': SESSION, 'agent_type': 'orion:software-engineer'}
    for agent_id, agent_type in (('astart1', 'Explore'), ('../../evil', 'orion:software-engineer'),
                                 ('a' * 65, 'orion:software-engineer')):
        r = hook(tmp_path, project, {**base, 'agent_id': agent_id, 'agent_type': agent_type})
        assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')
    assert not runs_dir(tmp_path).exists() and not (tmp_path / 'evil.json').exists()
    hook(tmp_path, project, {**base, 'agent_id': 'astart2'})
    assert [p.name for p in runs_dir(tmp_path).iterdir()] == ['astart2.json']


def test_foreground_stop_clears_the_run_start_and_writes_nothing(tmp_path, project):
    start_run(tmp_path, project, 'astart3', minutes_ago=5)
    write_transcript(tmp_path, 'astart3')
    hook(tmp_path, project, stop(tmp_path, 'astart3'))
    assert not (project / 'ROUNDS.csv').exists() and not list(runs_dir(tmp_path).iterdir())


def test_hooks_json_wires_subagent_start_to_the_rounds_log_only():
    hooks = json.loads((PLUGIN / 'hooks' / 'hooks.json').read_text(encoding='utf-8'))['hooks']
    assert [h['command'].split('run-hook.cmd ')[1].split('.py')[0] for m in hooks['SubagentStart'] for h in m['hooks']] == [
        'rounds_log']


@pytest.mark.parametrize('bad_start', [True, 'x', None, float('inf'), [1]])
def test_a_damaged_run_start_is_ignored_and_never_becomes_minutes(tmp_path, project, bad_start):
    start_background(tmp_path, project, 'abad1')
    write_transcript(tmp_path, 'abad1')
    hook(tmp_path, project, stop(tmp_path, 'abad1'))
    assert cli(tmp_path, project, 'abad1', '--round', '0', '--verdict', 'rejected')[0] == 0
    runs_dir(tmp_path).mkdir(parents=True, exist_ok=True)
    (runs_dir(tmp_path) / 'abad1.json').write_text(json.dumps({'start': bad_start}), encoding='utf-8')
    long_transcript(tmp_path, 'abad1', tokens=9000, end='2026-11-21T12:16:00Z')
    hook(tmp_path, project, stop(tmp_path, 'abad1'))
    data = rows(project / 'ROUNDS.csv')
    assert [r['duration_min'] for r in data] == ['13.0', ''] and data[1]['tool_uses'] == '3'
    assert not list(runs_dir(tmp_path).iterdir())


# --- Round 3: a labeled round is closed too; gaps left by the round-2 mutants -------------------------------------

def seed(project, *lines):
    log = project / 'ROUNDS.csv'
    log.write_bytes((HEADER + ''.join(line + '\n' for line in lines)).encode('utf-8'))
    return log


def test_a_round_label_without_a_verdict_closes_the_row_and_orion_round_cannot_relabel_it(tmp_path, project):
    log = seed(project, '2026-11-01,s1,0,worker,claude-opus-x,,,,,,,1350,4.0,,"round zero, verdict pending",ar3a,4,')
    round_zero = raw_records(log)[1]
    long_transcript(tmp_path, 'ar3a', tokens=200000, end='2026-11-21T12:16:00Z', tools=10)
    start_run(tmp_path, project, 'ar3a', minutes_ago=10)
    hook(tmp_path, project, stop(tmp_path, 'ar3a'))
    assert len(rows(log)) == 2, 'LABELED ROUND MERGED: the run was written into the round-0 row'
    assert raw_records(log)[1] == round_zero
    assert cli(tmp_path, project, 'ar3a', '--round', '1', '--verdict', 'approved')[0] == 0
    assert [(r['round'], r['verdict'], r['note']) for r in rows(log)] == [
        ('0', '', 'round zero, verdict pending'), ('1', 'approved', '')]
    assert raw_records(log)[1] == round_zero


def test_orion_round_refuses_a_different_round_on_a_labeled_last_row_and_writes_nothing(tmp_path, project):
    log = seed(project, '2026-11-01,s,0,worker,m,,,,,,,10,1.0,,zero,ar3b,3,')
    before = log.read_bytes()
    code, out, err = cli(tmp_path, project, 'ar3b', '--round', '1', '--verdict', 'approved')
    assert code == 1 and 'ar3b' in err and 'round 0' in err and '--round 0' in err, 'ROUND RELABELED: ' + err
    assert log.read_bytes() == before
    assert cli(tmp_path, project, 'ar3b', '--round', '0', '--verdict', 'rejected')[0] == 0
    assert rows(log)[0]['verdict'] == 'rejected'


def test_a_second_stop_of_round_one_updates_the_round_one_row_not_the_closed_one(tmp_path, project):
    log = project / 'ROUNDS.csv'
    first_round_then_resume(tmp_path, project, 'ar3c')
    round_zero = raw_records(log)[1]
    long_transcript(tmp_path, 'ar3c', tokens=250000, end='2026-11-21T12:30:00Z', tools=9)
    hook(tmp_path, project, stop(tmp_path, 'ar3c'))
    assert raw_records(log)[1] == round_zero, 'CLOSED ROW UPDATED BY A SECOND STOP'
    data = rows(log)
    assert len(data) == 2 and (data[1]['tokens'], data[1]['tool_uses']) == ('250000', '6')  # 9 in total, 3 in round 0


def test_unknown_tool_uses_on_an_open_row_stay_empty(tmp_path, project):
    log = seed(project, '2026-11-01,,,worker,m,,,,,,,10,1.0,,,ar3d,,')
    hook(tmp_path, project, stop(tmp_path, 'ar3d'))  # no transcript at all: the tool total is unknown
    assert rows(log)[0]['tool_uses'] == '', 'UNKNOWN TOOL USES WRITTEN'


def test_tool_uses_of_an_open_row_are_this_runs_total_minus_the_earlier_rows(tmp_path, project):
    log = seed(project, '2026-11-01,s,0,worker,m,,approved,,,,,10,1.0,,zero,ar3e,6,',
               '2026-11-02,,,worker,m,,,,,,,10,1.0,,,ar3e,,')
    long_transcript(tmp_path, 'ar3e', tokens=5000, end='2026-11-21T10:30:00Z', tools=6)
    hook(tmp_path, project, stop(tmp_path, 'ar3e'))
    assert rows(log)[1]['tool_uses'] == '0', 'EQUAL TOTAL TREATED AS UNKNOWN'
    long_transcript(tmp_path, 'ar3e', tokens=5000, end='2026-11-21T10:30:00Z', tools=4)
    seed(project, '2026-11-01,s,0,worker,m,,approved,,,,,10,1.0,,zero,ar3e,6,',
         '2026-11-02,,,worker,m,,,,,,,10,1.0,,,ar3e,,')
    hook(tmp_path, project, stop(tmp_path, 'ar3e'))
    assert rows(log)[1]['tool_uses'] == '', 'A TOTAL BELOW THE EARLIER ROWS WAS WRITTEN'


def test_earlier_rows_without_a_tool_uses_cell_make_this_runs_tool_uses_unknown(tmp_path, project):
    short = '2026-11-01,s,0,worker,m,,approved,,,,,10,1.0,,zero,ar3f'  # 16 cells: no tool_uses column
    log = seed(project, short, '2026-11-02,,,worker,m,,,,,,,10,1.0,,,ar3f,,')
    long_transcript(tmp_path, 'ar3f', tokens=5000, end='2026-11-21T10:30:00Z', tools=6)
    r = hook(tmp_path, project, stop(tmp_path, 'ar3f'))
    assert (r.returncode, r.stderr) == (0, b'')
    data = rows(log)
    assert (data[1]['tokens'], data[1]['tool_uses']) == ('5000', ''), 'TOOL USES GUESSED FROM A SHORT ROW'


def test_rows_shorter_than_the_agent_column_are_skipped_when_looking_for_an_agent(tmp_path, project):
    log = seed(project, ','.join(['2026-11-01', 's'] + [''] * 13),  # 15 cells: the agent column is the 16th
               '2026-11-02,,,worker,m,,,,,,,10,1.0,,,ar3g,2,')
    long_transcript(tmp_path, 'ar3g', tokens=7000, end='2026-11-21T10:30:00Z', tools=5)
    r = hook(tmp_path, project, stop(tmp_path, 'ar3g'))
    assert (r.returncode, r.stderr) == (0, b'')
    assert rows(log)[1]['tokens'] == '7000'
    assert cli(tmp_path, project, 'ar3g', '--role', 'reviewer')[0] == 0 and rows(log)[1]['role'] == 'reviewer'


# --- Round 4: any judgment cell closes a row (hook), and the CLI only writes judgment to an open row with a closure --

JUDGMENT_VALUES = {'stage': 's1', 'round': '0', 'level': 'high', 'verdict': 'rejected', 'blocking': '1', 'major': '2',
                   'minor': '3', 'red_green': 'yes', 'defects_after_approval': '4', 'note': 'kept', 'mutants': '5/0'}


def judgment_row(agent_id, **cells):
    """An agent row (tokens 10, 3 tool uses) with only the given judgment cells set."""
    v = {c: '' for c in JUDGMENT_VALUES} | cells
    return (f"2026-11-01,{v['stage']},{v['round']},worker,m,{v['level']},{v['verdict']},{v['blocking']},{v['major']},"
            f"{v['minor']},{v['red_green']},10,1.0,{v['defects_after_approval']},{v['note']},{agent_id},3,{v['mutants']}")


def hook_module(name):
    sys.path.insert(0, str(PLUGIN / 'hooks'))
    try:
        return __import__(name)
    finally:
        sys.path.remove(str(PLUGIN / 'hooks'))


def test_the_judgment_columns_are_the_ones_orion_round_writes():
    columns = {column for column, _ in hook_module('orion_round').OPTIONS.values()} - {'role'}
    assert set(hook_module('rounds_log').JUDGMENT_COLUMNS) == columns == set(JUDGMENT_VALUES)


@pytest.mark.parametrize('column', sorted(JUDGMENT_VALUES))
def test_a_row_with_only_this_judgment_cell_is_closed_and_a_resumed_run_gets_a_new_row(tmp_path, project, column):
    log = seed(project, judgment_row('ar4a', **{column: JUDGMENT_VALUES[column]}))
    round_zero = raw_records(log)[1]
    long_transcript(tmp_path, 'ar4a', tokens=90000, end='2026-11-21T11:00:00Z', tools=8)
    start_run(tmp_path, project, 'ar4a', minutes_ago=5)
    hook(tmp_path, project, stop(tmp_path, 'ar4a'))
    assert raw_records(log)[1] == round_zero, f'CLOSED ROW MERGED: {column} lost'
    data = rows(log)
    assert len(data) == 2 and data[1]['tokens'] == '90000' and data[1][column] == ''


@pytest.mark.parametrize('column', sorted(set(JUDGMENT_VALUES) - {'round', 'verdict'}))
def test_orion_round_refuses_a_judgment_field_on_an_open_row_unless_it_closes_the_row(tmp_path, project, column):
    log = seed(project, judgment_row('ar4b'))
    before = log.read_bytes()
    option = '--' + column.replace('_', '-')
    code, out, err = cli(tmp_path, project, 'ar4b', option, JUDGMENT_VALUES[column])
    assert code == 1 and '--round' in err and '--verdict' in err and 'ar4b' in err, 'OPEN ROW JUDGED: ' + err
    assert log.read_bytes() == before
    code = cli(tmp_path, project, 'ar4b', '--round', '0', '--verdict', 'approved', option, JUDGMENT_VALUES[column])[0]
    assert code == 0 and rows(log)[0][column] == JUDGMENT_VALUES[column] and rows(log)[0]['verdict'] == 'approved'


@pytest.mark.parametrize('only', ['--round', '--verdict'])
def test_orion_round_refuses_half_a_closure_on_an_open_row(tmp_path, project, only):
    log = seed(project, judgment_row('ar4c'))
    before = log.read_bytes()
    value = '0' if only == '--round' else 'approved'
    assert cli(tmp_path, project, 'ar4c', only, value)[0] == 1 and log.read_bytes() == before


def test_orion_round_still_sets_non_judgment_cells_of_an_open_row(tmp_path, project):
    log = seed(project, judgment_row('ar4d'))
    assert cli(tmp_path, project, 'ar4d', '--role', 'reviewer')[0] == 0 and rows(log)[0]['role'] == 'reviewer'


@pytest.mark.parametrize('args', [['--set-defects', 'ar4e', '2'], ['ar4e', '--defects-after-approval', '2']])
def test_defects_after_approval_go_to_the_approved_row_even_when_a_later_open_row_exists(tmp_path, project, args):
    log = seed(project, judgment_row('ar4e', round='0', verdict='approved'), judgment_row('ar4e'))
    assert cli(tmp_path, project, *args)[0] == 0
    data = rows(log)
    assert (data[0]['defects_after_approval'], data[1]['defects_after_approval']) == ('2', '')


def test_a_wrong_round_label_hint_says_to_fix_the_cell_by_hand(tmp_path, project):
    seed(project, judgment_row('ar4f', round='2', verdict='approved'))
    code, out, err = cli(tmp_path, project, 'ar4f', '--round', '1', '--verdict', 'approved')
    assert code == 1 and 'by hand' in err


def test_defects_with_a_note_go_to_the_last_judged_row_and_never_to_an_open_one(tmp_path, project):
    log = seed(project, judgment_row('ar5a', round='0', verdict='rejected'),
               judgment_row('ar5a', round='1', verdict='approved'), judgment_row('ar5a'))
    code = cli(tmp_path, project, 'ar5a', '--defects-after-approval', '1', '--note', 'commit abc123')[0]
    data = rows(log)
    assert code == 0, 'DEFECTS WITH NOTE REFUSED'
    assert [(r['defects_after_approval'], r['note']) for r in data] == [('', ''), ('1', 'commit abc123'), ('', '')]


def test_defects_with_only_open_rows_are_refused_without_suggesting_a_verdict_label(tmp_path, project):
    log = seed(project, judgment_row('ar5b'))
    before = log.read_bytes()
    code, out, err = cli(tmp_path, project, 'ar5b', '--defects-after-approval', '1')
    assert code == 1 and 'no row with a verdict' in err and 'approved' not in err and log.read_bytes() == before


# --- Agents inside a workflow: no PostToolUse Agent, so no pending launch -----------------------------------------

def workflow_transcript(tmp_path, agent_id, run='wf_a1b2-c3'):
    """The default transcript, moved to where Claude Code puts a workflow agent's."""
    source = write_transcript(tmp_path, agent_id)
    folder = source.parent / 'workflows' / run
    folder.mkdir(parents=True, exist_ok=True)
    return source.replace(folder / source.name)


def workflow_stop(tmp_path, agent_id, path, **extra):
    return {**stop(tmp_path, agent_id), 'agent_transcript_path': str(path), **extra}


@pytest.mark.parametrize('slash', ['/', '\\'])
def test_a_workflow_agent_gets_one_measured_row_and_a_repeated_stop_never_adds_one(tmp_path, project, slash):
    path = str(workflow_transcript(tmp_path, 'awf1')).replace('\\', '/').replace('/', slash)
    start_run(tmp_path, project, 'awf1', minutes_ago=4)
    r = hook(tmp_path, project, workflow_stop(tmp_path, 'awf1', path))
    assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')
    log = project / 'ROUNDS.csv'
    (row,) = rows(log)
    assert (row['agent'], row['role']) == ('awf1', 'worker')
    if os.name == 'nt' or slash == '/':  # elsewhere a backslash path cannot be opened: the fields stay empty
        assert (row['model'], row['tokens'], row['tool_uses']) == ('claude-sonnet-x', LAST_REQUEST_TOKENS, '3')
        assert abs(float(row['duration_min']) - 4.0) <= 0.5
    before = log.read_bytes()
    hook(tmp_path, project, workflow_stop(tmp_path, 'awf1', path))
    assert log.read_bytes() == before


def test_workflow_agents_stopping_together_get_one_row_each(tmp_path, project):
    ids = ['awfa', 'awfb']
    paths = {i: workflow_transcript(tmp_path, i) for i in ids}
    env = env_for(tmp_path, project)
    procs = [(subprocess.Popen([sys.executable, '-I', str(HOOK)], stdin=subprocess.PIPE, env=env), i)
             for i in ids * 3]
    for proc, agent_id in procs:
        proc.stdin.write(json.dumps(workflow_stop(tmp_path, agent_id, paths[agent_id])).encode('utf-8'))
        proc.stdin.close()
    assert [proc.wait(timeout=60) for proc, _ in procs] == [0] * len(procs)
    assert sorted(r['agent'] for r in rows(project / 'ROUNDS.csv')) == ids


@pytest.mark.parametrize('kind', ['missing', 'folder'])
def test_a_workflow_agent_with_an_unreadable_transcript_still_gets_its_row(tmp_path, project, kind):
    path = tmp_path / 'sessions' / SESSION / 'subagents' / 'workflows' / 'wf_x' / 'agent-awf2.jsonl'
    if kind == 'folder':
        path.mkdir(parents=True)
    hook(tmp_path, project, workflow_stop(tmp_path, 'awf2', path))
    (row,) = rows(project / 'ROUNDS.csv')
    assert (row['agent'], row['model'], row['tokens'], row['duration_min'], row['tool_uses']) == ('awf2', '', '', '', '')


def test_an_untracked_agent_inside_a_workflow_writes_nothing(tmp_path, project):
    path = workflow_transcript(tmp_path, 'awf3')
    hook(tmp_path, project, workflow_stop(tmp_path, 'awf3', path, agent_type='Explore'))
    assert not (project / 'ROUNDS.csv').exists()


@pytest.mark.parametrize('path', [
    's/subagents/workflows/agent-awf4.jsonl',
    's/subagents/wf_1/agent-awf4.jsonl',
    's/workflows/wf_1/agent-awf4.jsonl',
    's/subagents/workflows/wf_/agent-awf4.jsonl',
    's/subagents/workflows/run_1/agent-awf4.jsonl',
    's/subagents/workflows/wf_1/more/agent-awf4.jsonl',
    's/subagents/workflows-old/wf_1/agent-awf4.jsonl',
    's/my-subagents/workflows/wf_1/agent-awf4.jsonl',
    's/subagents/workflows/wf_1/agent-other.jsonl',
    's/subagents/workflows/wf_1/agent-awf4.jsonl.bak',
    'agent-awf4.jsonl',
    None,
    7,
])
def test_a_path_that_only_resembles_a_workflow_transcript_creates_no_row(tmp_path, project, path):
    r = hook(tmp_path, project, {**stop(tmp_path, 'awf4'), 'agent_transcript_path': path})
    assert (r.returncode, r.stdout, r.stderr) == (0, b'', b'')
    assert not (project / 'ROUNDS.csv').exists()
