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
