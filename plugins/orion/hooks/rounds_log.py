"""Rounds log writer: one measured row per finished worker or reviewer subagent.

Events (wired in hooks.json):
  * PostToolUse on Agent|Task, status "completed" (foreground run): writes the row from the native telemetry in
    tool_response (agentId, resolvedModel, totalTokens, totalDurationMs, totalToolUseCount).
  * PostToolUse on Agent|Task, status "async_launched" (background run, or a foreground run moved to the
    background): writes nothing yet; it stores the launch (model, type) in a pending file under
    ~/.claude/state/orion-rounds-pending/. Other statuses (remote_launched: a cloud session) are not logged.
  * SubagentStop: if the agent has a pending launch, writes the row from its transcript (tool uses, minutes, tokens)
    and the model stored at launch, then removes the pending file. Without a pending launch it does nothing: the
    foreground PostToolUse that follows writes that row.

Measured columns: date (local), role, model, agent, tokens, duration_min, tool_uses. Judgment columns stay empty;
the orchestrator sets them with `orion-round` (hooks/orion_round.py). Tokens = the context of the subagent's final
request (input + cache read + cache creation + output), the definition of totalTokens, kept for continuity with
earlier rows. Nothing is estimated: what is unknown stays empty.

Log: `rounds_log` from .claude/orion.json (relative, inside the project, *.csv), else the first existing of
ROUNDS.csv and docs/ROUNDS.csv, else ROUNDS.csv is created with the header. Rows follow the file's own header, so an
older header never gets shifted values; a log without an `agent` column is left alone. Each agent id gets one row.
Writes happen under a lock file and are a single append; other rows are never rewritten.
Threat table: docs/ROUNDS_LOG.md. Never blocks and never prints: always exit 0.
"""
import contextlib
import csv
import datetime
import io
import json
import os
import re
import sys
import time
from pathlib import Path

COLUMNS = ('date', 'stage', 'round', 'role', 'model', 'level', 'verdict', 'blocking', 'major', 'minor', 'red_green',
           'tokens', 'duration_min', 'defects_after_approval', 'note', 'agent', 'tool_uses', 'mutants')
LOG_CANDIDATES = ('ROUNDS.csv', 'docs/ROUNDS.csv')
SETTINGS = Path('.claude') / 'orion.json'
ROLE_BY_TYPE = {'software-engineer': 'worker', 'architecture-reviewer': 'reviewer'}
ROLES = {'worker', 'reviewer', 'orchestrator', 'visual-reviewer', 'user'}
AGENT_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
MODEL = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:@/\[\]-]{0,99}')
PATH_SEGMENT = re.compile(r'[A-Za-z0-9_][A-Za-z0-9._ -]*')
WINDOWS_DEVICE = re.compile(r'(con|prn|aux|nul|conin\$|conout\$|com[0-9]|lpt[0-9])(\..*)?', re.IGNORECASE)
LOCK_WAIT_S = 10.0
LOCK_STALE_S = 30.0
LOCK_POLL_S = 0.02
NEWLINE = '\n'
HANDBACK_TOOL = 'SubagentHandback'
TOKEN_FIELDS = ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens')


class LogError(Exception):
    """The log cannot be used safely; the message says why and how to fix it."""


def pending_dir() -> Path:
    return Path.home() / '.claude' / 'state' / 'orion-rounds-pending'


def settings(project_dir: Path) -> dict:
    try:
        value = json.loads((project_dir / SETTINGS).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def tracked_types(project_dir: Path) -> set:
    extra = settings(project_dir).get('rounds_tracked_agents')
    return set(ROLE_BY_TYPE) | ({str(x) for x in extra} if isinstance(extra, list) else set())


def base_type(agent_type) -> str:
    return str(agent_type or '').split(':')[-1]


def role_for(agent_type) -> str:
    kind = base_type(agent_type)
    return ROLE_BY_TYPE.get(kind) or (kind if kind in ROLES else '')


def _inside(path: Path, root: Path) -> bool:
    real, base = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(root))
    try:
        return os.path.commonpath([real, base]) == base
    except ValueError:  # different drives
        return False


def _checked_relative(rel: str) -> str:
    parts = re.split(r'[\\/]', rel)
    if (not rel or ':' in rel or rel.startswith(('/', '\\')) or not rel.lower().endswith('.csv')
            or any(not PATH_SEGMENT.fullmatch(p) or p.endswith(('.', ' ')) or p in ('.', '..')
                   or WINDOWS_DEVICE.fullmatch(p.strip()) for p in parts)):
        raise LogError(f'rounds_log {rel!r} in .claude/orion.json is not allowed: use a relative path inside the '
                       'project, made of letters, digits, "._- " and "/", ending in .csv, without Windows device '
                       'names such as NUL or COM1 (for example docs/ROUNDS.csv)')
    return '/'.join(parts)


def resolve_log(project_dir: Path) -> Path:
    """Return the canonical log path; raise LogError if it would leave the project or alias another file."""
    configured = settings(project_dir).get('rounds_log')
    if configured is not None and not (isinstance(configured, str) and configured.strip()):
        raise LogError('rounds_log in .claude/orion.json must be a non-empty string')
    if isinstance(configured, str):
        log = project_dir / _checked_relative(configured.strip())
    else:
        log = next((project_dir / c for c in LOG_CANDIDATES if (project_dir / c).is_file()),
                   project_dir / LOG_CANDIDATES[0])
    if not _inside(log, project_dir):
        raise LogError(f'{log} resolves outside the project {project_dir} (a link or junction?); '
                       'point rounds_log at a regular file inside the project')
    if log.exists() or log.is_symlink():
        st = os.stat(log)
        if not os.path.isfile(log):
            raise LogError(f'{log} is not a regular file')
        if st.st_nlink > 1:
            raise LogError(f'{log} has {st.st_nlink} hard links; keep the rounds log as a single plain file')
    # The canonical path: the hook and the CLI share one lock file, and a rewrite through a symlink updates its
    # target instead of replacing the link.
    return Path(os.path.realpath(log))


@contextlib.contextmanager
def locked(log: Path, wait_s: float = LOCK_WAIT_S):
    """Exclusive lock shared by the hook and the CLI: a lock file created with O_EXCL next to the log."""
    lock = log.with_name(log.name + '.lock')
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            with contextlib.suppress(OSError):
                if time.time() - os.stat(lock).st_mtime > LOCK_STALE_S:
                    os.unlink(lock)
                    continue
            if time.monotonic() > deadline:
                raise LogError(f'{lock} is held by another process; retry, or delete it if no Claude Code '
                               'session is writing the log') from None
            time.sleep(LOCK_POLL_S)
    try:
        os.close(fd)
        yield
    finally:
        with contextlib.suppress(OSError):
            os.unlink(lock)


def split_records(text: str) -> list:
    """Split CSV text into records exactly as csv.reader reads them, each kept verbatim with its line ending.

    A quote inside an unquoted field (5" screen) is plain text, as in csv; a quoted field may span lines. The text is
    fed to csv.reader one physical line at a time and the lines it consumed for each row form that record.
    """
    lines = re.findall(r'[^\n]*\n|[^\n]+$', text)
    consumed = []

    def feed():
        for line in lines:
            consumed.append(line)
            yield line

    records = []
    try:
        for _ in csv.reader(feed(), strict=True):
            records.append(''.join(consumed))
            consumed.clear()
    except csv.Error as exc:
        raise LogError(f'the log is not valid CSV near line {sum(r.count(chr(10)) for r in records) + 1} ({exc}); '
                       'close the open quote or remove the stray one in that row') from None
    for record in records:
        if len(list(csv.reader(io.StringIO(record)))) != 1:
            raise LogError(f'a record of the log does not read back as one row: {record[:80]!r}; fix that row')
    return records


def parse_record(record: str) -> list:
    return next(csv.reader(io.StringIO(record), strict=True), [])


def encode_row(fields, values: dict, newline: str) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator=newline).writerow([values.get(f, '') for f in fields])
    return out.getvalue()


class Table:
    """The log as records kept verbatim, plus its parsed header."""

    def __init__(self, text: str):
        self.records = split_records(text)
        if not self.records:
            raise LogError('the log is empty')
        head = self.records[0]
        self.fields = [f.strip().lstrip('﻿').strip() for f in parse_record(head)]
        self.newline = '\r\n' if head.endswith('\r\n') else NEWLINE
        if 'agent' not in self.fields:
            raise LogError('the log header has no "agent" column; add it so rows can be matched by agent id')
        self.agent_col = self.fields.index('agent')

    def find(self, agent_id: str):
        """Index of the record whose agent column equals agent_id, or None."""
        for i, record in enumerate(self.records[1:], start=1):
            row = parse_record(record)
            if len(row) > self.agent_col and row[self.agent_col].strip() == agent_id:
                return i
        return None

    def text(self) -> str:
        return ''.join(self.records)


def read_text(log: Path) -> str:
    try:
        return log.read_bytes().decode('utf-8')
    except UnicodeDecodeError as exc:
        raise LogError(f'{log} is not valid UTF-8 ({exc.reason} at byte {exc.start}); save it as UTF-8') from None


def append_row(log: Path, values: dict) -> bool:
    """Append one row for values['agent'] unless that agent already has one. True if a row was written."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with locked(log):
        text = read_text(log) if log.exists() else ''
        if not text:
            payload = encode_row(COLUMNS, {c: c for c in COLUMNS}, NEWLINE)
            table = Table(payload)
        elif not text.strip():
            raise LogError(f'{log} holds only blank space; delete it so the header is written again')
        else:
            table = Table(text)
            payload = '' if text.endswith('\n') else table.newline
        if table.find(values['agent']) is not None:
            return False
        payload += encode_row(table.fields, values, table.newline)
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, 'O_BINARY', 0))
        with os.fdopen(fd, 'wb') as fh:
            fh.write(payload.encode('utf-8'))
            fh.flush()
            os.fsync(fh.fileno())
    return True


def request_tokens(usage) -> int:
    """input + cache read + cache creation + output of one request: the definition of totalTokens."""
    return sum(v for v in (usage.get(k) for k in TOKEN_FIELDS) if isinstance(v, int) and not isinstance(v, bool))


def transcript_usage(path: Path) -> dict:
    """Tokens of the last request, tool uses, minutes and first model of a subagent transcript.

    Undecodable bytes are replaced and unreadable lines skipped, so one bad byte never loses the row.
    """
    last_usage, tool_ids, stamps, model = None, set(), [], ''
    with path.open(encoding='utf-8', errors='replace') as fh:
        for n, line in enumerate(fh):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            stamp = entry.get('timestamp')
            if isinstance(stamp, str):
                with contextlib.suppress(ValueError):
                    stamps.append(datetime.datetime.fromisoformat(stamp.replace('Z', '+00:00')))
            message = entry.get('message')
            if entry.get('type') != 'assistant' or not isinstance(message, dict):
                continue
            model = model or str(message.get('model') or '')
            if isinstance(message.get('usage'), dict):
                last_usage = message['usage']
            content = message.get('content')
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get('type') == 'tool_use' and block.get('name') != HANDBACK_TOOL:
                    tool_ids.add(block.get('id') or f'line-{n}-{len(tool_ids)}')
    minutes = round((max(stamps) - min(stamps)).total_seconds() / 60, 1) if len(stamps) > 1 else None
    return {'tokens': None if last_usage is None else request_tokens(last_usage), 'tool_uses': len(tool_ids),
            'minutes': minutes, 'model': model}


def _model(value) -> str:
    value = str(value or '')
    return value if MODEL.fullmatch(value) else ''


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


def _cell(value) -> str:
    return '' if value is None else str(value)


def row_values(agent_id, agent_type, model, tokens, minutes, tool_uses) -> dict:
    return {'date': datetime.date.today().isoformat(), 'role': role_for(agent_type), 'model': _model(model),
            'agent': agent_id, 'tokens': _cell(tokens), 'duration_min': _cell(minutes), 'tool_uses': _cell(tool_uses)}


def _pending_file(agent_id: str) -> Path:
    return pending_dir() / f'{agent_id}.json'


def on_agent_result(payload: dict, project_dir: Path):
    """completed: write the row from the native telemetry. async_launched: remember the launch for SubagentStop.

    Any other status (remote_launched: a cloud session with no local transcript or stop event) is not logged.
    """
    response = payload.get('tool_response')
    if not isinstance(response, dict):
        return
    tool_input = payload.get('tool_input')
    if not isinstance(tool_input, dict):
        tool_input = {}
    agent_id = str(response.get('agentId') or '')
    agent_type = response.get('agentType') or tool_input.get('subagent_type') or ''
    if not AGENT_ID.fullmatch(agent_id) or base_type(agent_type) not in tracked_types(project_dir):
        return
    status = response.get('status')
    if status == 'completed':
        tokens = _number(response.get('totalTokens'))
        duration = _number(response.get('totalDurationMs'))
        tool_uses = _number(response.get('totalToolUseCount'))
        append_row(resolve_log(project_dir), row_values(
            agent_id, agent_type, response.get('resolvedModel'), None if tokens is None else int(tokens),
            None if duration is None else round(duration / 60000, 1), None if tool_uses is None else int(tool_uses)))
    elif status == 'async_launched':
        pending_dir().mkdir(parents=True, exist_ok=True)
        _pending_file(agent_id).write_text(json.dumps({'model': _model(response.get('resolvedModel')),
                                                       'agent_type': str(agent_type)}), encoding='utf-8')


def on_subagent_stop(payload: dict, project_dir: Path):
    agent_id = str(payload.get('agent_id') or '')
    if not AGENT_ID.fullmatch(agent_id):
        return
    pending = _pending_file(agent_id)
    try:
        launch = json.loads(pending.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return  # foreground run: the PostToolUse that follows writes its row
    launch = launch if isinstance(launch, dict) else {}
    agent_type = payload.get('agent_type') or launch.get('agent_type') or ''
    if base_type(agent_type) not in tracked_types(project_dir):
        return
    path = payload.get('agent_transcript_path')
    usage = {}
    if isinstance(path, str) and Path(path).name == f'agent-{agent_id}.jsonl':
        try:
            usage = transcript_usage(Path(path))
        except (OSError, ValueError):
            usage = {}  # unreadable transcript: the row is still written, with the unknown fields empty
    append_row(resolve_log(project_dir), row_values(
        agent_id, agent_type, launch.get('model') or usage.get('model'), usage.get('tokens'), usage.get('minutes'),
        usage.get('tool_uses')))
    with contextlib.suppress(OSError):
        pending.unlink()


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode('utf-8') or '{}')
        if not isinstance(payload, dict):
            return 0
        project_dir = Path(os.environ.get('CLAUDE_PROJECT_DIR') or payload.get('cwd') or '.')
        event = payload.get('hook_event_name')
        if event == 'SubagentStop':
            on_subagent_stop(payload, project_dir)
        elif event == 'PostToolUse' and payload.get('tool_name') in ('Agent', 'Task'):
            on_agent_result(payload, project_dir)
    except Exception:  # a logging hook must never block or print an error
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
