"""Tests for hooks/research_source_gate.py: ask before a WebFetch host outside the curated research sources."""
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1]
PLUGIN = HOOKS.parent
GATE = HOOKS / 'research_source_gate.py'
sys.path.insert(0, str(HOOKS))
import research_source_gate  # noqa: E402  (in-process, so orion-mutate can prove it loads the copy under test)


@pytest.fixture
def run(monkeypatch, capsys):
    """run(url, project=None, payload=None) -> (exit code, stdout, stderr); calls main() in-process."""
    def _run(url, project=None, payload=None):
        payload = payload if payload is not None else {'tool_name': 'WebFetch', 'tool_input': {'url': url, 'prompt': 'x'}}
        if project is None:
            monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
            monkeypatch.chdir(Path(__file__).parent)  # no .claude/orion.json there
        else:
            monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(project))
        monkeypatch.setattr(sys, 'stdin', io.StringIO(payload if isinstance(payload, str) else json.dumps(payload)))
        rc = research_source_gate.main()
        captured = capsys.readouterr()
        return rc, captured.out, captured.err
    return _run


def config(tmp_path, data):
    (tmp_path / '.claude').mkdir(exist_ok=True)
    (tmp_path / '.claude' / 'orion.json').write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')


def ask(result):
    rc, out, err = result
    assert rc == 0 and err == ''
    d = json.loads(out)
    assert set(d) == {'hookSpecificOutput'}
    h = d['hookSpecificOutput']
    assert h['hookEventName'] == 'PreToolUse' and h['permissionDecision'] == 'ask'
    return h['permissionDecisionReason']


@pytest.mark.parametrize('url', [
    'https://docs.python.org/3/library/json.html', 'https://github.com/anthropics/claude-code', 'http://nodejs.org',
    'https://docs.github.com/en', 'https://learn.microsoft.com/en-us/dotnet/', 'https://nvd.nist.gov/vuln/detail/CVE-2024-1',
    'https://martinfowler.com/bliki/', 'docs.pytest.org/en/stable/', 'https://www.w3.org/TR/WCAG22/',
])
def test_listed_host_passes_silently(run, url):
    assert run(url) == (0, '', '')


@pytest.mark.parametrize('url', ['https://www.nist.gov/', 'https://a.b.docs.python.org/', 'https://api.github.com/repos'])
def test_subdomain_of_a_listed_host_passes(run, url):
    assert run(url) == (0, '', '')


@pytest.mark.parametrize('url,host', [
    ('https://evilgithub.com/x', 'evilgithub.com'),
    ('https://github.com.evil.com/x', 'github.com.evil.com'),
    ('https://notnodejs.org', 'notnodejs.org'),
    ('https://example.com/', 'example.com'),
    ('https://stackoverflow.com/q/1', 'stackoverflow.com'),
    ('https://python.org/', 'python.org'),
    ('https://org/', 'org'),
    ('https://evil.com/?u=https://docs.python.org', 'evil.com'),
    ('https://evil.com/docs.python.org', 'evil.com'),
    ('https://evil.com#@docs.python.org', 'evil.com'),
])
def test_unlisted_and_lookalike_hosts_ask_with_the_host(run, url, host):
    reason = ask(run(url))
    assert host in reason and 'research_domains' in reason and 'curated research sources' in reason


@pytest.mark.parametrize('url', [
    'https://DOCS.Python.ORG/3/', 'https://docs.python.org:443/3/', 'https://user@docs.python.org/', 'https://user:pw@docs.python.org:8080/x',
    'https://docs.python.org./3/', 'https://docs.python.org../3/', 'HTTPS://Docs.Python.Org', '  https://docs.python.org/x  ',
    'https://doc\ts.python.org/', 'https://docs.python.org\n/x',
])
def test_normalisation_keeps_listed_hosts_listed(run, url):
    assert run(url) == (0, '', '')


@pytest.mark.parametrize('url,host', [
    ('https://docs.python.org@evil.com/', 'evil.com'),
    ('https://docs.python.org:pw@evil.com:8080/', 'evil.com'),
    ('https://evil.com\\@docs.python.org/', 'evil.com'),
    ('https://evil.com\\docs.python.org', 'evil.com'),
    ('https://EVIL.com./x', 'evil.com'),
    ('https://evil.com:443', 'evil.com'),
])
def test_userinfo_port_case_dot_and_backslash_cannot_hide_the_real_host(run, url, host):
    reason = ask(run(url))
    assert host in reason and 'docs.python.org' not in reason.split(' is not in')[0]


def test_idn_is_compared_in_punycode(run, tmp_path):
    reason = ask(run('https://nodejs.org。evil.com/'))  # ideographic full stop is a dot under IDNA
    assert 'nodejs.org.evil.com' in reason
    reason = ask(run('https://bücher.example/'))
    assert 'xn--bcher-kva.example' in reason
    config(tmp_path, {'research_domains': ['bücher.example']})
    assert run('https://BÜCHER.example/x', tmp_path) == (0, '', '')
    assert run('https://xn--bcher-kva.example/x', tmp_path) == (0, '', '')


@pytest.mark.parametrize('url', ['', 'file:///etc/passwd', 'ftp://docs.python.org/x', 'https://', 'https:///docs.python.org', 'javascript:alert(1)',
                                 'https://exa mple.com', 'https://-bad.com', 'https://bad..com', 'https://ex_ample.com', 'https://[::1]/', 'https://127.0.0.1/'])
def test_unusable_or_odd_hosts_ask(run, url):
    assert 'is not in the curated' in ask(run(url))


def test_url_without_host_says_so(run):
    assert 'no readable host in the URL' in ask(run('file:///etc/passwd'))


def test_research_domains_from_config_extends_the_list(run, tmp_path):
    config(tmp_path, {'research_domains': ['example.com', 'Docs.Corp.Example.', 'a/b', 'has space.com', 5, None, '']})
    assert run('https://example.com/x', tmp_path) == (0, '', '')
    assert run('https://sub.example.com/x', tmp_path) == (0, '', '')
    assert run('https://docs.corp.example/x', tmp_path) == (0, '', '')
    assert run('https://docs.python.org/', tmp_path) == (0, '', '')
    for url in ('https://notexample.com/', 'https://corp.example/', 'https://a/'):
        ask(run(url, tmp_path))
    assert 'example.com' in ask(run('https://notexample.com/', None)) and run('https://example.com/', None)[1] != ''


def test_leading_wildcard_is_stripped_and_single_label_entries_are_ignored(run, tmp_path):
    """F10: `*.example.com` means example.com and its subdomains; `com` must not allow every .com host."""
    config(tmp_path, {'research_domains': ['*.wild.example', ' *.pad.example ', 'com', 'org', '*.net', '*.', '*', 'localhost']})
    assert run('https://wild.example/x', tmp_path) == (0, '', '')
    assert run('https://a.b.wild.example/x', tmp_path) == (0, '', '')
    assert run('https://pad.example/x', tmp_path) == (0, '', '')
    for url in ('https://evilgithub.com/', 'https://github.com.evil.com/', 'https://example.org/', 'https://x.net/', 'https://localhost/',
                'https://notwild.example/'):
        ask(run(url, tmp_path))
    assert research_source_gate.extra_domains(tmp_path) == ['wild.example', 'pad.example']


@pytest.mark.parametrize('data', ['{broken', '[1, 2]', '"text"', '', {'research_domains': 'example.com'}, {'research_domains': {'a': 1}},
                                  {'research_domains': None}, {}])
def test_malformed_config_is_ignored(run, tmp_path, data):
    config(tmp_path, data)
    assert run('https://docs.python.org/', tmp_path) == (0, '', '')
    assert 'example.com' in ask(run('https://example.com/', tmp_path))


def test_project_dir_falls_back_to_payload_cwd(run, tmp_path):
    config(tmp_path, {'research_domains': ['example.com']})
    payload = {'tool_name': 'WebFetch', 'cwd': str(tmp_path), 'tool_input': {'url': 'https://example.com/', 'prompt': 'x'}}
    assert run(None, payload=payload) == (0, '', '')


@pytest.mark.parametrize('payload', ['', 'not json', '[]', '"x"', '{}', {'tool_name': 'WebFetch'}, {'tool_name': 'WebFetch', 'tool_input': 'x'},
                                     {'tool_name': 'WebFetch', 'tool_input': {}}, {'tool_name': 'WebFetch', 'tool_input': {'url': 5}},
                                     {'tool_name': 'WebFetch', 'tool_input': {'url': None}}])
def test_unreadable_input_prints_nothing(run, payload):
    assert run(None, payload=payload) == (0, '', '')


@pytest.mark.parametrize('tool', ['WebSearch', 'Bash', 'Agent', None])
def test_other_tools_are_untouched(run, tool):
    payload = {'tool_name': tool, 'tool_input': {'url': 'https://example.com/', 'query': 'x', 'allowed_domains': ['example.com']}}
    assert run(None, payload=payload) == (0, '', '')


def test_failure_in_the_domain_list_never_denies(run, monkeypatch):
    monkeypatch.setattr(research_source_gate, 'DOMAINS_FILE', Path(__file__).parent / 'no-such-file.txt')
    assert run('https://example.com/') == (0, '', '')
    monkeypatch.setattr(research_source_gate, 'read_domains', lambda p: 1 / 0)
    assert run('https://example.com/') == (0, '', '')


def test_domains_file_parsing_skips_comments_blanks_and_junk(tmp_path):
    f = tmp_path / 'd.txt'
    f.write_text('# comment\n\n  Docs.Python.org  # trailing\nbad host\n# x.com\nnodejs.org.\n', encoding='utf-8')
    assert research_source_gate.read_domains(f) == ['docs.python.org', 'nodejs.org']


def test_the_real_process_asks_and_passes():
    def cli(url):
        payload = {'tool_name': 'WebFetch', 'tool_input': {'url': url, 'prompt': 'x'}}
        r = subprocess.run([sys.executable, '-I', str(GATE)], input=json.dumps(payload), capture_output=True, text=True, timeout=30,
                           env={**os.environ, 'CLAUDE_PROJECT_DIR': str(Path(__file__).parent)})
        return r.returncode, r.stdout, r.stderr
    assert cli('https://docs.python.org/3/') == (0, '', '')
    assert 'evilgithub.com' in ask(cli('https://evilgithub.com/'))


# One source of truth ------------------------------------------------------------------------------------------------------
def table_hosts():
    skill = (PLUGIN / 'skills' / 'research' / 'SKILL.md').read_text(encoding='utf-8')
    start = skill.index('| Area | Domains |')
    rows = skill[start:skill.index('\n\n', start)].splitlines()[2:]
    return sorted(item.strip() for row in rows for item in re.sub(r'\([^)]*\)', '', row.strip('|').split('|')[1]).split(','))


def test_skill_table_and_domains_file_list_the_same_hosts():
    file_hosts = sorted(research_source_gate.read_domains(research_source_gate.DOMAINS_FILE))
    assert len(file_hosts) > 40 and file_hosts == table_hosts()
    assert len(set(file_hosts)) == len(file_hosts)
    assert 'domains.txt' in (PLUGIN / 'skills' / 'research' / 'SKILL.md').read_text(encoding='utf-8')


def test_every_listed_host_is_a_plain_lower_case_host():
    for line in research_source_gate.DOMAINS_FILE.read_text(encoding='utf-8').splitlines():
        entry = line.split('#', 1)[0].strip()
        assert not entry or re.fullmatch(r'[a-z0-9.-]+', entry) and '.' in entry


# Registration -------------------------------------------------------------------------------------------------------------
def test_registered_in_hooks_json_with_the_launcher_and_timeout():
    hooks = json.loads((HOOKS / 'hooks.json').read_text(encoding='utf-8'))['hooks']['PreToolUse']
    (entry,) = [e for e in hooks if e['matcher'] == 'WebFetch']
    (h,) = entry['hooks']
    assert h['type'] == 'command' and h['timeout'] == 10 and h['onFailure'] == 'continue'
    assert h['command'] == 'cd "${CLAUDE_PLUGIN_ROOT}/hooks"; ./run-hook.cmd research_source_gate.py; exit $LASTEXITCODE'
    assert (HOOKS / 'run-hook.cmd').exists() and GATE.exists()


# URLs that urlsplit rejects must ask, not fail open (audit finding M3) -----------------------------------------------------
@pytest.mark.parametrize('url', [
    'https://a／b@evil.example.net/page', 'https://x＃y@evil.example.net/', 'https://u：p@evil.example.net/',
    'https://evil.example.net／.docs.python.org/', 'https://[evil.example.net/', 'https://evil.example.net]/',
    'https://℀@evil.example.net/', 'https://[docs.python.org/',
])
def test_url_that_cannot_be_parsed_asks_and_says_so(run, url):
    reason = ask(run(url))
    assert 'could not be parsed' in reason and 'research_source_gate:' in reason


def test_parse_failure_in_the_url_helper_is_a_specific_error():
    with pytest.raises(research_source_gate.UnparsableUrl):
        research_source_gate.url_host('https://[evil.example.net/')
