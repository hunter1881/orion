"""PreToolUse hook on WebFetch: ask the user before fetching a host outside the curated research sources.

Why (decision 2026-11-27): skill `research` says the web is used only from a curated list and that any other domain needs
the user's permission, but nothing enforced it. This hook makes Claude Code ask.

What it does: reads `tool_input.url` of a WebFetch call. If the host is one of the curated domains, a subdomain of one,
or one of `research_domains` in the project's .claude/orion.json, it prints nothing and exits 0 (the normal permission
flow). Otherwise it prints, with exit 0:
  {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": "..."}}
so the user decides; the reason names the host. It never denies: on any internal error (unreadable input, missing or
broken domain list) it prints nothing and the normal permission flow applies.

The curated list has one source of truth: skills/research/domains.txt (one host per line, `#` comments), read here and
mirrored in the table of skills/research/SKILL.md (a test keeps them equal).

Host normalisation: the URL is stripped of control characters, backslashes are read as slashes (as browsers do, so
`https://evil.com\\@docs.github.com` is evil.com), userinfo and port are dropped, the host is lower-cased, trailing dots
are removed and non-ASCII names are compared in punycode. A host matches a listed domain when it is equal to it or ends
with `.<domain>`; `evilgithub.com` does not match `github.com`. A URL with no usable host asks.
WebSearch is not gated: its `allowed_domains` is an optional result filter, not the host that is read.
"""
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

DOMAINS_FILE = Path(__file__).resolve().parent.parent / 'skills' / 'research' / 'domains.txt'
SETTINGS = Path('.claude') / 'orion.json'
CONTROL = re.compile(r'[\x00-\x20\x7f]')
HOST_OK = re.compile(r'^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$')


def normalize_host(host: str):
    """The lower-case ASCII (punycode) host without trailing dots, or None when it is not a plain host name."""
    host = host.strip().lower().rstrip('.')
    try:
        host = host.encode('idna').decode('ascii')
    except UnicodeError:
        return None
    return host if HOST_OK.match(host) else None


class UnparsableUrl(ValueError):
    """The URL cannot be split into parts safely, so its host cannot be known."""


def url_host(url: str):
    """The normalised host of `url`, or None when there is none; raises UnparsableUrl when it cannot be parsed."""
    url = CONTROL.sub('', str(url)).replace('\\', '/')
    if '://' not in url:
        url = 'https://' + url.lstrip('/')
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() not in ('http', 'https'):
            return None
        return normalize_host(parts.hostname or '')
    except ValueError as err:  # e.g. an unbalanced bracket or a character that normalises into a delimiter
        raise UnparsableUrl(str(err)) from None


def read_domains(path: Path) -> list:
    domains = []
    for line in path.read_text(encoding='utf-8').splitlines():
        entry = line.split('#', 1)[0].strip()
        host = normalize_host(entry) if entry else None
        if host:
            domains.append(host)
    return domains


def extra_domains(project_dir: Path) -> list:
    """`research_domains` of .claude/orion.json: valid host names with a dot only (a leading `*.` is
    stripped); anything else is ignored."""
    try:
        value = json.loads((project_dir / SETTINGS).read_text(encoding='utf-8')).get('research_domains')
    except (OSError, ValueError, AttributeError):
        return []
    if not isinstance(value, list):
        return []
    names = [v.strip()[2:] if v.strip().startswith('*.') else v for v in value if isinstance(v, str)]
    hosts = (normalize_host(v) for v in names)
    return [h for h in hosts if h and '.' in h]  # a single label such as "com" would allow a whole top-level domain


def listed(host: str, domains: list) -> bool:
    return any(host == d or host.endswith('.' + d) for d in domains)


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or '{}')
        if not isinstance(payload, dict) or payload.get('tool_name') != 'WebFetch':
            return 0
        tool_input = payload.get('tool_input')
        if not isinstance(tool_input, dict) or not isinstance(tool_input.get('url'), str):
            return 0
        try:
            host, unparsable = url_host(tool_input['url']), False
        except UnparsableUrl:
            host, unparsable = None, True
        project_dir = Path(os.environ.get('CLAUDE_PROJECT_DIR') or payload.get('cwd') or '.')
        if host is not None and listed(host, read_domains(DOMAINS_FILE) + extra_domains(project_dir)):
            return 0
        shown = 'a host that could not be read (the URL could not be parsed)' if unparsable else (
            host or 'no readable host in the URL')
        reason = ('research_source_gate: %s is not in the curated research sources (skill research). Allow it only if '
                  'the user agrees; to allow its host for good, add it to "research_domains" in .claude/orion.json.' % shown)
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'ask',
                                                 'permissionDecisionReason': reason}}))
    except Exception:  # fail safe: never deny, the normal permission flow applies
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
