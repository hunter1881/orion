"""SessionStart reminder: rounds missing from the rounds log, and approvals not yet checked for later defects.

Why: in practice a written rule did not keep the rounds log up to date (no rows for two days, and the post-approval
defect column empty in every row). The defect column is what proves a lighter process did not lower quality, so this
makes the gap visible at every session start.

The log is `rounds_log` from `.claude/orion.json` when set, else the first that exists of LOG_CANDIDATES; no log means
nothing to report (silent exit 0). Extra subagent types to track can be listed in `rounds_tracked_agents`.
Columns may be Spanish (fecha, etapa, ronda, rol, nivel, veredicto, defectos_tras_aprobar, agente) or English
(date, stage, round, role, level, verdict, defects_after_approval, agent); per field the first non-empty one wins.

What it reports (stdout, added to the session context; nothing when there is nothing to report):
  1. Finished worker/reviewer subagents (namespaced or not) that started on or after the tracking start and whose
     agent id is not in the agent column. Tracking start = the earliest date of a row that has an agent id.
  2. Approval rows (from the tracking start, or from the first dated row when no row has an agent id) whose
     post-approval defect count is empty. Empty means "not checked yet"; 0 means "checked, none found".
  3. Rows whose role, level or verdict is outside the fixed English sets, dated on or after the adoption date:
     the log's first date when it uses English column names, or `rounds_fixed_values_from` in
     `.claude/orion.json` for a Spanish-column log. Without either, this check is off (no guessing).
  4. Rows whose date is not ISO (YYYY-MM-DD), as one line, because they are skipped by the other checks.
It never blocks and never prints an error: any failure exits 0 with no output, because it is a reminder.
"""
import csv
import datetime
import json
import os
import re
import sys
from pathlib import Path

LOG_CANDIDATES = ('ROUNDS.csv', 'docs/ROUNDS.csv')
COLUMNS = {
    'date': ('fecha', 'date'), 'stage': ('etapa', 'stage'), 'round': ('ronda', 'round'), 'role': ('rol', 'role'),
    'level': ('nivel', 'level'), 'verdict': ('veredicto', 'verdict'),
    'defects': ('defectos_tras_aprobar', 'defects_after_approval'), 'agent': ('agente', 'agent'),
}
TRACKED_TYPES = {'software-engineer', 'architecture-reviewer'}
APPROVAL_WORDS = ('aprob', 'approv')
MAX_LISTED = 12
FIXED_VALUES = {
    'role': {'worker', 'reviewer', 'orchestrator', 'visual-reviewer', 'scene-planner', 'user'},
    'level': {'low', 'medium', 'high'},
    'verdict': {'delivered', 'approved', 'approved-with-minors', 'rejected', 'stopped'},
}
AGENT_ID = re.compile(r'a[0-9a-f]{8,}')
SETTINGS = Path('.claude') / 'orion.json'


def settings(project_dir: Path) -> dict:
    try:
        value = json.loads((project_dir / SETTINGS).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def find_log(project_dir: Path):
    configured = settings(project_dir).get('rounds_log')
    candidates = ([configured] if isinstance(configured, str) and configured.strip() else []) + list(LOG_CANDIDATES)
    for rel in candidates:
        if (project_dir / rel).is_file():
            return project_dir / rel
    return None


def tracked_types(project_dir: Path) -> set:
    extra = settings(project_dir).get('rounds_tracked_agents')
    return TRACKED_TYPES | ({str(x) for x in extra} if isinstance(extra, list) else set())


def iso(value):
    try:
        return datetime.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def read_rows(log: Path):
    """Rows as dicts keyed by COLUMNS, plus the column name actually used per field and whether headers are English."""
    with log.open(encoding='utf-8', newline='') as fh:
        reader = csv.DictReader(fh)
        raw = list(reader)
        fields = reader.fieldnames or []
    names_used = {key: next((a for a in names if a in fields), names[-1]) for key, names in COLUMNS.items()}
    english = all(names[-1] in fields for key, names in COLUMNS.items() if key in ('role', 'level', 'verdict')) \
        and not any(names[0] in fields for key, names in COLUMNS.items() if key in ('role', 'level', 'verdict'))
    rows = []
    for r in raw:
        row = {}
        for key, names in COLUMNS.items():
            row[key] = next((str(r[a]).strip() for a in names if r.get(a) not in (None, '') and str(r[a]).strip()), '')
        row['day'] = iso(row['date'])
        rows.append(row)
    return rows, names_used, english


def _start_date(transcript: Path):
    with transcript.open(encoding='utf-8') as fh:
        for line in fh:
            try:
                stamp = json.loads(line).get('timestamp')
            except (ValueError, AttributeError):
                continue
            if stamp:
                return datetime.datetime.fromisoformat(stamp.replace('Z', '+00:00')).astimezone().date()
    return None


def missing_agents(rows, transcripts_dir: Path, tracked=TRACKED_TYPES):
    tagged = [r for r in rows if AGENT_ID.fullmatch(r['agent']) and r['day']]
    if not tagged:
        return [], None
    logged = {r['agent'] for r in rows if AGENT_ID.fullmatch(r['agent'])}
    start = min(r['day'] for r in tagged)
    missing = []
    for meta_path in sorted(transcripts_dir.glob('*/subagents/agent-*.meta.json')):
        try:
            meta = json.loads(meta_path.read_text(encoding='utf-8'))
        except ValueError:
            continue
        kind = str(meta.get('agentType') or '').split(':')[-1]
        if kind not in tracked or meta.get('finished') is not True:
            continue
        transcript = meta_path.with_name(meta_path.name.replace('.meta.json', '.jsonl'))
        agent_id = transcript.stem.removeprefix('agent-')
        if agent_id in logged or not transcript.is_file():
            continue
        began = _start_date(transcript)
        if began is not None and began >= start:
            missing.append(f"{began} {agent_id} {meta.get('agentType')}: {meta.get('description', '')}")
    return missing, start


def unchecked_approvals(rows, start):
    dated = [r['day'] for r in rows if r['day']]
    if start is None:
        start = min(dated, default=None)
    if start is None:
        return []
    return [f"{r['date']} {r['stage']} {r['round']} {r['role']}" for r in rows
            if r['day'] and r['day'] >= start and r['verdict'].lower().startswith(APPROVAL_WORDS) and not r['defects']]


def adoption_date(rows, english, project_dir: Path):
    if english:
        return min((r['day'] for r in rows if r['day']), default=None)
    try:
        value = json.loads((project_dir / SETTINGS).read_text(encoding='utf-8')).get('rounds_fixed_values_from')
    except (OSError, ValueError, AttributeError):
        return None
    return iso(value)


def off_values(rows, names_used, adopted):
    if adopted is None:
        return []
    found = []
    for r in rows:
        if not r['day'] or r['day'] < adopted:
            continue
        bad = [f"{names_used[c]} {r[c]!r}" for c, allowed in FIXED_VALUES.items() if r[c] not in allowed]
        if bad:
            found.append(f"{r['date']} {r['stage']} {r['round']}: {', '.join(bad)}")
    return found


def report(project_dir: Path, transcripts_dir: Path) -> list[str]:
    log = find_log(project_dir)
    if log is None:
        return []
    rows, names_used, english = read_rows(log)
    name = log.relative_to(project_dir).as_posix()
    missing, start = missing_agents(rows, transcripts_dir, tracked_types(project_dir))
    unchecked = unchecked_approvals(rows, start)
    adopted = adoption_date(rows, english, project_dir)
    off = off_values(rows, names_used, adopted)
    bad_dates = [f"{r['date'] or '(empty)'} {r['stage']} {r['round']}" for r in rows if not r['day'] and any(r.values())]
    lines = []
    if missing:
        lines.append(f'Rounds log: {len(missing)} finished agent round(s) have no row in {name} '
                     f"(add one per round, with its id in the {names_used['agent']} column):")
        lines += [f'  - {m}' for m in missing[:MAX_LISTED]]
    if unchecked:
        lines.append(f"Rounds log: {len(unchecked)} approval(s) with {names_used['defects']} empty. When a later "
                     'stage, a visual gate or the user finds a defect in an approved stage, add it to that approval '
                     'row; write 0 once the next stage in the same area closes with none:')
        lines += [f'  - {u}' for u in unchecked[:MAX_LISTED]]
    if off:
        allowed = '; '.join(f"{names_used[c]}: {', '.join(sorted(v))}" for c, v in FIXED_VALUES.items())
        lines.append(f'Rounds log: {len(off)} row(s) dated {adopted} or later use values outside the fixed sets '
                     f'({allowed}). Fix them in {name}:')
        lines += [f'  - {o}' for o in off[:MAX_LISTED]]
    if bad_dates:
        lines.append(f"Rounds log: {len(bad_dates)} row(s) in {name} have a {names_used['date']} that is not "
                     'YYYY-MM-DD, so the checks above skip them:')
        lines += [f'  - {b}' for b in bad_dates[:MAX_LISTED]]
    return lines


def main() -> int:
    try:
        getattr(sys.stdout, 'reconfigure')(encoding='utf-8', errors='replace')
        payload = json.loads(sys.stdin.read() or '{}')
        transcripts_dir = Path(payload['transcript_path']).parent
        project_dir = Path(os.environ.get('CLAUDE_PROJECT_DIR') or payload.get('cwd') or '.')
        lines = report(project_dir, transcripts_dir)
        if lines:
            print('\n'.join(lines))
    except Exception:  # a reminder must never break the session or print an error
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
