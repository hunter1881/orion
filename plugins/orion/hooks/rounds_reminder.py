"""SessionStart reminder: rounds missing from the rounds log, and approvals not yet checked for later defects.

Why: in practice a written rule did not keep the rounds log up to date (no rows for two days, and the post-approval
defect column empty in every row). The defect column is what proves a lighter process did not lower quality, so this
makes the gap visible at every session start.

The log is found by rounds_log.resolve_log, the same rule the writer hook uses (`rounds_log` from `.claude/orion.json`
when set, else the first that exists of ROUNDS.csv and docs/ROUNDS.csv); no log means nothing to report (silent
exit 0), and a `rounds_log` setting the writer refuses is reported, because then no row is being written. Extra subagent types to track can be listed in `rounds_tracked_agents`.
Expected columns include: date, stage, round, role, level, verdict, defects_after_approval, agent.

What it reports (stdout, added to the session context; nothing when there is nothing to report):
  1. Finished worker/reviewer subagents (namespaced or not) that started on or after the tracking start and whose
     agent id is not in the agent column. Tracking start = the earliest date of a row that has an agent id.
  2. Approval rows (from the tracking start, or from the first dated row when no row has an agent id) whose
     defects_after_approval is empty. Empty means "not checked yet"; 0 means "checked, none found".
  3. Rows whose role, level or verdict is outside the fixed sets (an empty level or verdict is not invalid: it is item 5).
  4. Rows whose date is not ISO (YYYY-MM-DD), as one line, because they are skipped by the other checks.
  5. Hook-written rows (with an agent id) whose level or verdict is still empty, listed once by agent id.
It never blocks and never prints an error: any failure exits 0 with no output, because it is a reminder.
"""
import csv
import datetime
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I drops the script folder; this one is the plugin's own

import rounds_log  # noqa: E402

FIELDS = ('date', 'stage', 'round', 'role', 'level', 'verdict', 'defects_after_approval', 'agent')
TRACKED_TYPES = set(rounds_log.ROLE_BY_TYPE)
APPROVAL_PREFIX = 'approv'
MAX_LISTED = 12
WAITING_COLUMNS = ('level', 'verdict')  # set by `orion-round` after the hook wrote the row
FIXED_VALUES = {
    'role': {'worker', 'reviewer', 'orchestrator', 'visual-reviewer', 'user'},
    'level': {'low', 'medium', 'high'},
    'verdict': {'delivered', 'approved', 'approved-with-minors', 'rejected', 'stopped'},
}
AGENT_ID = re.compile(r'a[0-9a-f]{8,}')
def find_log(project_dir: Path):
    log = rounds_log.resolve_log(project_dir)
    return log if log.is_file() else None


def tracked_types(project_dir: Path) -> set:
    return rounds_log.tracked_types(project_dir)


def iso(value):
    try:
        return datetime.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def read_rows(log: Path):
    with log.open(encoding='utf-8', newline='') as fh:
        raw = list(csv.DictReader(fh))
    rows = []
    for r in raw:
        row: dict = {k: str(r.get(k) or '').strip() for k in FIELDS}
        row['day'] = iso(row['date'])
        rows.append(row)
    return rows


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
    if start is None:
        start = min((r['day'] for r in rows if r['day']), default=None)
    if start is None:
        return []
    return [f"{r['date']} {r['stage']} {r['round']} {r['role']}" for r in rows
            if r['day'] and r['day'] >= start and r['verdict'].lower().startswith(APPROVAL_PREFIX)
            and not r['defects_after_approval']]


def off_values(rows):
    found = []
    for r in rows:
        if not r['day']:
            continue
        hook_row = bool(AGENT_ID.fullmatch(r['agent']))
        # Empty is "not labeled yet" only for the judgment columns of a hook-written row (see waiting_labels);
        # an empty role, or any empty value on a hand row, stays invalid.
        bad = [f"{c} {r[c]!r}" for c, allowed in FIXED_VALUES.items()
               if r[c] not in allowed and not (not r[c] and hook_row and c in WAITING_COLUMNS)]
        if bad:
            found.append(f"{r['date']} {r['stage']} {r['round']}: {', '.join(bad)}")
    return found


def waiting_labels(rows):
    """Agent ids of hook-written rows whose level or verdict `orion-round` has not set yet."""
    return [r['agent'] for r in rows if r['day'] and AGENT_ID.fullmatch(r['agent'])
            and (not r['level'] or not r['verdict'])]


def report(project_dir: Path, transcripts_dir: Path) -> list:
    try:
        log = find_log(project_dir)
    except rounds_log.LogError as exc:
        return [f'Rounds log: no rows are being written: {exc}']
    if log is None:
        return []
    rows = read_rows(log)
    name = Path(os.path.relpath(log, os.path.realpath(project_dir))).as_posix()
    missing, start = missing_agents(rows, transcripts_dir, tracked_types(project_dir))
    unchecked = unchecked_approvals(rows, start)
    off = off_values(rows)
    waiting = waiting_labels(rows)
    bad_dates = [f"{r['date'] or '(empty)'} {r['stage']} {r['round']}" for r in rows
                 if not r['day'] and any(v for k, v in r.items() if k != 'day')]
    lines = []
    if missing:
        lines.append(f'Rounds log: {len(missing)} finished agent round(s) have no row in {name} '
                     '(the rounds_log hook writes one when an agent finishes, so it did not run for these: check that '
                     'Python 3.11+ is on PATH and the hooks are enabled. `orion-round` only edits rows that exist, '
                     'so these rounds stay unlogged; fix the hooks so later rounds are recorded):')
        lines += [f'  - {m}' for m in missing[:MAX_LISTED]]
    if unchecked:
        lines.append(f'Rounds log: {len(unchecked)} approval(s) with defects_after_approval empty. When a later stage, '
                     'a visual gate or the user finds a defect in an approved stage, record it with '
                     '`orion-round --set-defects <agent-id> N`; '
                     'write 0 once the next stage in the same area closes with none:')
        lines += [f'  - {u}' for u in unchecked[:MAX_LISTED]]
    if off:
        allowed = '; '.join(f"{c}: {', '.join(sorted(v))}" for c, v in FIXED_VALUES.items())
        lines.append(f'Rounds log: {len(off)} row(s) use values outside the fixed sets ({allowed}). Fix them in {name}:')
        lines += [f'  - {o}' for o in off[:MAX_LISTED]]
    if waiting:
        shown = ', '.join(waiting[:MAX_LISTED]) + (f' (+{len(waiting) - MAX_LISTED} more)' if len(waiting) > MAX_LISTED else '')
        lines.append(f'Rounds log: {len(waiting)} row(s) in {name} still wait for their labels. For each, run '
                     f'`orion-round <agent-id> --stage ... --round ... --level ... --verdict ...`: {shown}')
    if bad_dates:
        lines.append(f'Rounds log: {len(bad_dates)} row(s) in {name} have a date that is not YYYY-MM-DD, '
                     'so the checks above skip them:')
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
