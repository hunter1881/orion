"""Rounds log writer: one measured row per worker or reviewer subagent, kept current at its last stop.

Events (wired in hooks.json):
  * PostToolUse on Agent|Task, status "completed" (foreground run): writes the row from the native telemetry in
    tool_response (agentId, resolvedModel, totalTokens, totalDurationMs, totalToolUseCount).
  * PostToolUse on Agent|Task, status "async_launched" (background run, or a foreground run moved to the
    background): writes nothing yet; it stores the launch (model, type) in a pending file under
    ~/.claude/state/orion-rounds-pending/. Other statuses (remote_launched: a cloud session) are not logged.
  * SubagentStop: writes the row from the agent's transcript (tool uses, minutes, tokens) and the model stored at
    launch, then removes the pending file. An agent that already has a row (a resumed agent stops again) gets that
    row updated in place. Without a pending launch and without a row it does nothing: the foreground PostToolUse that
    follows writes that row. The exception is an agent inside a workflow (its transcript is
    .../subagents/workflows/wf_<id>/agent-<agent_id>.jsonl): no PostToolUse Agent ever comes for it, so this event
    writes its row.

Measured columns: date (local), role, model, agent, tokens, duration_min, tool_uses. Judgment columns stay empty;
the orchestrator sets them with `orion-round` (hooks/orion_round.py). Tokens = the context of the subagent's final
request (input + cache read + cache creation + output), the definition of totalTokens, kept for continuity with
earlier rows. Nothing is estimated: what is unknown stays empty.

One row per agent id, also when the agent is resumed (same id, new round): the row is updated in place with the
latest tokens and the largest minutes and tool uses seen; the judgment columns are never touched. Docs: docs/ROUNDS_LOG.md.

Context alarm: when a hand-back passes `context_alarm_tokens` (.claude/orion.json, default 250000), the hook puts a
warning in front of the orchestrator with PostToolUse `hookSpecificOutput.additionalContext`. SubagentStop output
cannot reach the parent session (it only feeds the subagent), so a background agent's alarm is stored under
~/.claude/state/orion-context-alarms/ and delivered once, at the next Agent|Task PostToolUse of the same session.

Log: `rounds_log` from .claude/orion.json (relative, inside the project, *.csv), else the first existing of
ROUNDS.csv and docs/ROUNDS.csv, else ROUNDS.csv is created with the header. Rows follow the file's own header, so an
older header never gets shifted values; a log without an `agent` column is left alone. A new row is a single append;
an update rewrites the file atomically (temporary file + replace) under the same lock, every other record
byte-identical. Threat table: docs/ROUNDS_LOG.md. Never blocks: always exit 0; the only output is the alarm.
"""
import contextlib
import csv
import datetime
import io
import json
import math
import os
import re
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I drops the script folder; this one is the plugin's own

import safe_path  # noqa: E402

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
ALARM_DEFAULT_TOKENS = 250000
ALARM_KEEP_S = 7 * 24 * 3600  # an alarm nobody collected (its session is gone) is dropped after a week
REPLACE_ATTEMPTS = 40  # with REPLACE_RETRY_S: up to 2 s for a handle held briefly by another process
REPLACE_RETRY_S = 0.05
TOKEN_FIELDS = ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens', 'output_tokens')


class LogError(Exception):
    """The log cannot be used safely; the message says why and how to fix it."""


def pending_dir() -> Path:
    return Path.home() / '.claude' / 'state' / 'orion-rounds-pending'


def runs_dir() -> Path:
    return Path.home() / '.claude' / 'state' / 'orion-rounds-runs'


def alarm_dir() -> Path:
    return Path.home() / '.claude' / 'state' / 'orion-context-alarms'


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


_inside = safe_path.inside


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
    defect = safe_path.file_defect(log)
    if defect and defect[0] == 'not_regular':
        raise LogError(f'{log} is not a regular file')
    if defect:
        raise LogError(f'{log} has {defect[1]} hard links; keep the rounds log as a single plain file')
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

    def find_all(self, agent_id: str) -> list:
        """Indexes of every record of this agent, in file order (one per round)."""
        found = []
        for i, record in enumerate(self.records[1:], start=1):
            row = parse_record(record)
            if len(row) > self.agent_col and row[self.agent_col].strip() == agent_id:
                found.append(i)
        return found

    def text(self) -> str:
        return ''.join(self.records)


def read_text(log: Path) -> str:
    try:
        return log.read_bytes().decode('utf-8')
    except UnicodeDecodeError as exc:
        raise LogError(f'{log} is not valid UTF-8 ({exc.reason} at byte {exc.start}); save it as UTF-8') from None


def write_atomic(log: Path, text: str):
    fd, tmp = tempfile.mkstemp(prefix=log.name + '.', suffix='.tmp', dir=log.parent)
    try:
        with os.fdopen(fd, 'wb') as fh:
            fh.write(text.encode('utf-8'))
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, log)
                break
            except PermissionError:  # Windows: a brief handle (stat, realpath, an indexer) blocks the replace
                if attempt == REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(REPLACE_RETRY_S)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def updated_record(table, index: int, changes: dict) -> str:
    """The record at index with changes applied; cells beyond the header and a missing final newline are kept."""
    record = table.records[index]
    cells = parse_record(record)
    row = dict(zip(table.fields, cells + [''] * (len(table.fields) - len(cells))))
    row.update(changes)
    newline = '\r\n' if record.endswith('\r\n') else (NEWLINE if record.endswith(NEWLINE) else '')
    extra = cells[len(table.fields):]
    new = encode_row(table.fields + [f'_{i}' for i in range(len(extra))],
                     {**row, **{f'_{i}': v for i, v in enumerate(extra)}}, newline or NEWLINE)
    return new if newline else new[:-1]


def _count(value):
    """A finite non-negative number read from a cell or a new value, else None."""
    try:
        number = float(str(value).strip())
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _minutes(value) -> str:
    return str(round(value, 1))


def measured_changes(table, old: dict, new: dict, run=None, prior_tools=0) -> dict:
    """What a later stop changes in an open row: only measured cells, only columns the header has.

    Tokens: the latest value (the context of the last request). Without `run` (a native `completed` result) minutes
    and tool uses are totals that never go down. With `run` (a SubagentStop): the minutes of this run are ADDED when
    the run start is known and left alone otherwise (the transcript span would count idle time), and the tool uses
    are the transcript total minus what earlier rows of the agent already hold (`prior_tools`, None = unknown).
    Model and role are filled only when empty. Judgment columns are never touched.
    """
    changes = {}
    if str(new.get('tokens', '')) != '' and str(new['tokens']) != old.get('tokens', ''):
        changes['tokens'] = str(new['tokens'])
    if run is None:
        for column in ('duration_min', 'tool_uses'):
            latest, before = _count(new.get(column)), _count(old.get(column))
            if latest is not None and (before is None or latest > before):
                changes[column] = str(new[column])
    else:
        if run['minutes'] is not None:
            before = _count(old.get('duration_min')) or 0.0
            changes['duration_min'] = _minutes(before + run['minutes'])
        tools = run_tools(run, prior_tools)
        before = _count(old.get('tool_uses'))
        if tools is not None and (before is None or tools > before):
            changes['tool_uses'] = str(tools)
    for column in ('model', 'role'):
        if new.get(column) and not old.get(column, '').strip():
            changes[column] = new[column]
    return {c: v for c, v in changes.items() if c in table.fields}


def run_tools(run, prior_tools):
    """Tool uses of the latest run: the transcript total minus the earlier rows' tool uses; None if unknown."""
    total = run.get('tool_total')
    if total is None or prior_tools is None or total - prior_tools < 0:
        return None
    return int(total - prior_tools)


# The cells the orchestrator writes with `orion-round`. A row with any of them set is a closed round.
JUDGMENT_COLUMNS = ('stage', 'round', 'level', 'verdict', 'blocking', 'major', 'minor', 'red_green',
                    'defects_after_approval', 'note', 'mutants')


def is_closed(row: dict) -> bool:
    """True when any judgment cell of the row (a dict column -> text) is set."""
    return any(str(row.get(c, '')).strip() for c in JUDGMENT_COLUMNS)


def prior_tool_uses(table, indexes):
    """Sum of the tool uses held by these records of one agent; None if any of them is empty or not a number."""
    total = 0
    column = table.fields.index('tool_uses') if 'tool_uses' in table.fields else None
    for i in indexes:
        cells = parse_record(table.records[i])
        value = _count(cells[column]) if column is not None and column < len(cells) else None
        if value is None:
            return None
        total += value
    return total


def record_row(log: Path, values: dict, create: bool = True, run=None) -> str:
    """Write the measured cells of values['agent']: append its row, or update it in place, or open a new round row.

    One row per round: when the agent's latest row already has any judgment cell set (the orchestrator closed or
    labeled that round) a new run is a new round and gets a NEW row carrying only that run's tokens, minutes and
    tool uses; that row is never touched. A row with none is still open and is updated in place.
    `run` (SubagentStop only) is {'minutes': active minutes of this run or None, 'tool_total': tool uses in the
    transcript or None}. Returns 'appended', 'updated', 'unchanged' or 'skipped' (create=False and no row yet).
    """
    if not create and not log.exists():
        return 'skipped'
    log.parent.mkdir(parents=True, exist_ok=True)
    with locked(log):
        text = read_text(log) if log.exists() else ''
        if not text:
            if not create:
                return 'skipped'
            payload = encode_row(COLUMNS, {c: c for c in COLUMNS}, NEWLINE)
            table = Table(payload)
        elif not text.strip():
            raise LogError(f'{log} holds only blank space; delete it so the header is written again')
        else:
            table = Table(text)
            payload = '' if text.endswith(NEWLINE) else table.newline
        indexes = table.find_all(values['agent'])
        if not indexes:
            if not create:
                return 'skipped'
            return _append(log, payload, encode_row(table.fields, values, table.newline))
        last = indexes[-1]
        cells = parse_record(table.records[last])
        old = {f: (cells[i].strip() if i < len(cells) else '') for i, f in enumerate(table.fields)}
        prior = prior_tool_uses(table, indexes[:-1])
        if is_closed(old):  # any judgment cell set: new run, new row
            row = {**values, **{c: old[c] for c in ('model', 'role') if old.get(c)}}  # the same agent, the same model
            if run is not None:
                tools = run_tools(run, prior_tool_uses(table, indexes))
                if run['minutes'] is None and not tools:
                    return 'unchanged'  # the same run reported twice, or nothing new to record
                row['duration_min'] = '' if run['minutes'] is None else _minutes(run['minutes'])
                row['tool_uses'] = '' if tools is None else str(tools)
            return _append(log, payload, encode_row(table.fields, row, table.newline))
        changes = measured_changes(table, old, values, run, prior)
        if not changes:
            return 'unchanged'
        before = list(table.records)
        table.records[last] = updated_record(table, last, changes)
        new_text = table.text()
        after = split_records(new_text)
        if len(after) != len(before) or any(a != b for i, (a, b) in enumerate(zip(after, before)) if i != last):
            raise LogError(f'the update would change how the other rows of {log.name} are read, so nothing was '
                           'written; check the quotes in the rows near that agent id')
        write_atomic(log, new_text)
    return 'updated'


def _append(log: Path, payload: str, record: str) -> str:
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, 'O_BINARY', 0))
    with os.fdopen(fd, 'wb') as fh:
        fh.write((payload + record).encode('utf-8'))
        fh.flush()
        os.fsync(fh.fileno())
    return 'appended'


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


def alarm_threshold(project_dir: Path) -> int:
    """`context_alarm_tokens` from .claude/orion.json when it is a positive whole number, else the default."""
    value = settings(project_dir).get('context_alarm_tokens')
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else ALARM_DEFAULT_TOKENS


def alarm_message(agent_id: str, agent_type, tokens: int, threshold: int) -> str:
    return (f'CONTEXT ALARM: agent {agent_id} ({base_type(agent_type) or "subagent"}) handed back with {tokens} tokens '
            f'of context, above the {threshold} threshold (context_alarm_tokens in .claude/orion.json). Every step of '
            'that agent re-reads its whole context, so do not resume it or send it more work. Have it stop at a clean '
            'point with the stage state file current, and give the rest of the task, and any correction round, to a '
            'fresh agent with the snapshot ref, the findings and the state file (skills agent-efficiency, "Context '
            'alarm", and orchestrate-stages, step 4).')


def _session(payload: dict) -> str:
    session = str(payload.get('session_id') or '')
    return session if AGENT_ID.fullmatch(session) else ''


def _alarm_file(session: str, agent_id: str) -> Path:
    return alarm_dir() / f'{session}.{agent_id}.json'  # neither id can hold a dot: no prefix clashes


def store_alarm(payload: dict, agent_id: str, text: str):
    """Keep a background agent's alarm until the next PostToolUse of its session can show it to the orchestrator."""
    session = _session(payload)
    if session:
        alarm_dir().mkdir(parents=True, exist_ok=True)
        _alarm_file(session, agent_id).write_text(json.dumps({'text': text}), encoding='utf-8')


def collect_alarms(session: str) -> dict:
    """Take (read and delete) the stored alarms of this session, by agent id; drop the ones nobody collected."""
    found = {}
    folder = alarm_dir()
    if not session or not folder.is_dir():
        return found
    for path in folder.glob('*.json'):
        with contextlib.suppress(OSError, ValueError):
            if time.time() - path.stat().st_mtime > ALARM_KEEP_S:
                path.unlink()
            elif path.name.startswith(session + '.'):
                text = json.loads(path.read_text(encoding='utf-8')).get('text')
                path.unlink()
                if isinstance(text, str):
                    found[path.name[len(session) + 1:-len('.json')]] = text
    return found


def on_agent_result(payload: dict, project_dir: Path) -> dict:
    """completed: write or update the row from the native telemetry. async_launched: remember the launch for
    SubagentStop. Any other status (remote_launched: a cloud session with no local transcript or stop event) is not
    logged. Returns the alarm texts to show the orchestrator, by agent id: the stored ones of this session plus this
    hand-back's own when its context is over the threshold. A log that cannot be written never hides an alarm.
    """
    alarms = collect_alarms(_session(payload))
    response = payload.get('tool_response')
    if not isinstance(response, dict):
        return alarms
    tool_input = payload.get('tool_input')
    if not isinstance(tool_input, dict):
        tool_input = {}
    agent_id = str(response.get('agentId') or '')
    agent_type = response.get('agentType') or tool_input.get('subagent_type') or ''
    if not AGENT_ID.fullmatch(agent_id) or base_type(agent_type) not in tracked_types(project_dir):
        return alarms
    status = response.get('status')
    if status == 'completed':
        tokens = _number(response.get('totalTokens'))
        duration = _number(response.get('totalDurationMs'))
        tool_uses = _number(response.get('totalToolUseCount'))
        tokens = None if tokens is None else int(tokens)
        threshold = alarm_threshold(project_dir)
        if tokens is not None and tokens > threshold:
            alarms[agent_id] = alarm_message(agent_id, agent_type, tokens, threshold)
        with contextlib.suppress(Exception):
            record_row(resolve_log(project_dir), row_values(
                agent_id, agent_type, response.get('resolvedModel'), tokens,
                None if duration is None else round(duration / 60000, 1),
                None if tool_uses is None else int(tool_uses)))
    elif status == 'async_launched':
        pending_dir().mkdir(parents=True, exist_ok=True)
        _pending_file(agent_id).write_text(json.dumps({'model': _model(response.get('resolvedModel')),
                                                       'agent_type': str(agent_type)}), encoding='utf-8')
    return alarms


def on_subagent_start(payload: dict, project_dir: Path):
    """Remember when a run of a tracked agent starts (a spawn or a resume), to measure its active minutes at the stop."""
    agent_id = str(payload.get('agent_id') or '')
    if not AGENT_ID.fullmatch(agent_id) or base_type(payload.get('agent_type')) not in tracked_types(project_dir):
        return
    runs_dir().mkdir(parents=True, exist_ok=True)
    (runs_dir() / f'{agent_id}.json').write_text(json.dumps({'start': time.time()}), encoding='utf-8')


def take_run_minutes(agent_id: str):
    """Active minutes of the run that is stopping (now minus its recorded start); the start is consumed. None if the
    start was not recorded: the idle gaps of a transcript span are never counted as work."""
    path = runs_dir() / f'{agent_id}.json'
    try:
        start = json.loads(path.read_text(encoding='utf-8')).get('start')
    except (OSError, ValueError, AttributeError):
        return None
    with contextlib.suppress(OSError):
        path.unlink()
    if isinstance(start, bool) or not isinstance(start, (int, float)) or not math.isfinite(start):
        return None
    return max(0.0, time.time() - start) / 60


def is_workflow_transcript(path: str, agent_id: str) -> bool:
    """True for .../subagents/workflows/wf_<id>/agent-<agent_id>.jsonl, with either slash."""
    parts = path.replace('\\', '/').split('/')[-4:]
    return (len(parts) == 4 and parts[:2] == ['subagents', 'workflows'] and parts[3] == f'agent-{agent_id}.jsonl'
            and parts[2].startswith('wf_') and len(parts[2]) > len('wf_'))


def on_subagent_stop(payload: dict, project_dir: Path):
    """Write the agent's row from its transcript, or update the row it already has (a resumed agent stops again).

    Nothing is printed: a SubagentStop hook's output goes to the subagent, not to the orchestrator.
    """
    agent_id = str(payload.get('agent_id') or '')
    if not AGENT_ID.fullmatch(agent_id):
        return
    pending = _pending_file(agent_id)
    run_minutes = take_run_minutes(agent_id)
    try:
        launch = json.loads(pending.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        launch = None  # foreground run, or a resumed agent: only an existing row is updated
    launched = launch is not None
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
    threshold = alarm_threshold(project_dir)
    if usage.get('tokens') is not None and usage['tokens'] > threshold:
        with contextlib.suppress(OSError):
            store_alarm(payload, agent_id, alarm_message(agent_id, agent_type, usage['tokens'], threshold))
    minutes = run_minutes if run_minutes is not None else usage.get('minutes')
    record_row(resolve_log(project_dir), row_values(
        agent_id, agent_type, launch.get('model') or usage.get('model'), usage.get('tokens'),
        None if minutes is None else _minutes(minutes), usage.get('tool_uses')),
        create=launched or (isinstance(path, str) and is_workflow_transcript(path, agent_id)),
        run={'minutes': run_minutes, 'tool_total': usage.get('tool_uses')})
    with contextlib.suppress(OSError):
        pending.unlink()


def alarm_output(alarms: dict) -> str:
    if not alarms:
        return ''
    return json.dumps({'hookSpecificOutput': {'hookEventName': 'PostToolUse',
                                              'additionalContext': '\n'.join(alarms.values())}})


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode('utf-8') or '{}')
        if not isinstance(payload, dict):
            return 0
        project_dir = Path(os.environ.get('CLAUDE_PROJECT_DIR') or payload.get('cwd') or '.')
        event = payload.get('hook_event_name')
        if event == 'SubagentStart':
            on_subagent_start(payload, project_dir)
        elif event == 'SubagentStop':
            on_subagent_stop(payload, project_dir)
        elif event == 'PostToolUse' and payload.get('tool_name') in ('Agent', 'Task'):
            output = alarm_output(on_agent_result(payload, project_dir))
            if output:
                sys.stdout.write(output)
        elif event == 'PostToolUse' and payload.get('tool_name') == 'SendMessage':
            # A message to an agent (a resume): no row to write; the queued alarms reach the orchestrator at once.
            output = alarm_output(collect_alarms(_session(payload)))
            if output:
                sys.stdout.write(output)
    except Exception:  # a logging hook must never block or print an error
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
