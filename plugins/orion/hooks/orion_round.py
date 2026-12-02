"""orion-round: set the judgment fields of a rounds-log row, found by its agent id.

The measured fields (date, role, model, tokens, minutes, tool uses) are written by the rounds_log hook. This command
fills what only the orchestrator knows:

  orion-round <agent-id> [--stage S] [--round N] [--role R] [--level low|medium|high]
              [--verdict delivered|approved|approved-with-minors|rejected|stopped] [--blocking N] [--major N]
              [--minor N] [--red-green TEXT] [--defects-after-approval N] [--note TEXT] [--mutants D/S]
  orion-round --set-defects <agent-id> N        (a defect found later in an approved stage)

Each option replaces its field: to keep an earlier note, repeat it inside the new --note text.
An agent has one row per round. The row changed is the agent's last one, or the one holding `--round N` when exactly
one does (two rows with the same round for one agent are refused).
The log is found as the hook finds it (CLAUDE_PROJECT_DIR, else the nearest ancestor of the current folder that holds
the project's .claude/orion.json (a git worktree without its own file uses its main checkout's), else the current
folder: see project_lookup; `rounds_log` in .claude/orion.json).
Values are checked against fixed sets; an unknown agent id is refused. The file is rewritten
atomically (temporary file + replace) under the same lock as the hook; every other record stays byte-identical, and
nothing is written if the new text would not read back as the same records.
Exit codes: 0 updated, 1 the log or the row cannot be used, 2 invalid arguments.
"""
import argparse
import re
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I drops the script folder; this one is the plugin's own

import project_lookup  # noqa: E402
import rounds_log  # noqa: E402

DESCRIPTION = ('Set the judgment fields of a rounds-log row, found by its agent id. '
               'Each option replaces its field.')
LEVELS = ('low', 'medium', 'high')
VERDICTS = ('delivered', 'approved', 'approved-with-minors', 'rejected', 'stopped')
TEXT_MAX = 500
# Spreadsheet formula starters, with their full-width and minus-sign look-alikes.
FORMULA_START = ('=', '+', '-', '@', '＝', '＋', '－', '＠', '−')
# Unicode categories refused in text: control, invisible format, line and paragraph breaks, surrogates, unassigned.
NOT_IN_TEXT = {'Cc', 'Cf', 'Zl', 'Zp', 'Cs', 'Co', 'Cn'}
MUTANTS = re.compile(r'[0-9]{1,6}/[0-9]{1,6}')
COUNT = re.compile(r'[0-9]{1,6}')
OPEN_ELSEWHERE = 'is open in another program; close the file in Excel or another program and rerun'

# option -> (column, kind)
OPTIONS = {
    'stage': ('stage', 'text'), 'round': ('round', 'count'), 'role': ('role', 'role'), 'level': ('level', 'level'),
    'verdict': ('verdict', 'verdict'), 'blocking': ('blocking', 'count'), 'major': ('major', 'count'),
    'minor': ('minor', 'count'), 'red_green': ('red_green', 'text'),
    'defects_after_approval': ('defects_after_approval', 'count'), 'note': ('note', 'text'),
    'mutants': ('mutants', 'mutants'),
}


class Invalid(Exception):
    pass


def check(option: str, kind: str, raw: str) -> str:
    flag = '--' + option.replace('_', '-')
    value = raw.strip()
    if kind == 'count':
        if not COUNT.fullmatch(value):
            raise Invalid(f'{flag} {raw!r}: use a whole number written with 0-9, 0 or more (for example {flag} 2)')
        return str(int(value))
    if kind == 'level' and value not in LEVELS:
        raise Invalid(f'{flag} {raw!r}: use one of {", ".join(LEVELS)}')
    if kind == 'verdict' and value not in VERDICTS:
        raise Invalid(f'{flag} {raw!r}: use one of {", ".join(VERDICTS)}')
    if kind == 'role' and value not in rounds_log.ROLES:
        raise Invalid(f'{flag} {raw!r}: use one of {", ".join(sorted(rounds_log.ROLES))}')
    if kind == 'mutants' and not MUTANTS.fullmatch(value):
        raise Invalid(f'{flag} {raw!r}: use detected/survivors, two whole numbers written with 0-9 '
                      f'(for example {flag} 14/0)')
    if kind == 'text':
        if not value:
            raise Invalid(f'{flag} is empty: give the text, or leave the option out')
        if any(unicodedata.category(ch) in NOT_IN_TEXT for ch in value):
            raise Invalid(f'{flag}: write it on one line, without tabs, control or invisible characters')
        if len(value) > TEXT_MAX:
            raise Invalid(f'{flag}: {len(value)} characters; keep it to {TEXT_MAX}')
        if value.startswith(FORMULA_START):
            raise Invalid(f'{flag} {raw!r}: do not start with = + - or @ (a spreadsheet would run it as a formula); '
                          'start with a word')
    return value


def parse(argv: list):
    if argv[:1] == ['--set-defects']:
        if len(argv) != 3:
            raise Invalid('usage: orion-round --set-defects <agent-id> N')
        argv = [argv[1], '--defects-after-approval', argv[2]]
    parser = argparse.ArgumentParser(prog='orion-round', description=DESCRIPTION, allow_abbrev=False)
    parser.add_argument('agent_id')
    for option in OPTIONS:
        parser.add_argument('--' + option.replace('_', '-'), dest=option)
    args = parser.parse_args(argv)
    agent_id = args.agent_id.strip()
    if not rounds_log.AGENT_ID.fullmatch(agent_id):
        raise Invalid(f'agent id {args.agent_id!r}: use the id from the hand-back notice (letters, digits, - and _)')
    changes = {}
    for option, (column, kind) in OPTIONS.items():
        raw = getattr(args, option)
        if raw is not None:
            changes[column] = check(option, kind, raw)
    if not changes:
        raise Invalid('nothing to set: give at least one option, for example --verdict approved')
    return agent_id, changes


def target_index(table, agent_id: str, changes: dict, log: Path) -> int:
    """The row to change: the agent's row of `--round N` when exactly one has that round, else its last row.

    An agent has one row per round (a resumed agent gets a new row after its round was closed). `--round N` on a
    round that no row holds yet is how the orchestrator closes the newest row, so it falls back to the last row,
    unless that row already holds another round. Defects found after approval go to the agent's last row with a
    verdict, even when a later open row exists. Judgment fields on an open row must close it: --round and --verdict.
    """
    indexes = table.find_all(agent_id)
    if not indexes:
        raise rounds_log.LogError(f'no row with agent id {agent_id!r} in {log}; check the id in the hand-back '
                                  'notice (the hook writes the row when the agent finishes)')

    def cell(i: int, name: str) -> str:
        cells = rounds_log.parse_record(table.records[i])
        return cells[table.fields.index(name)].strip() if name in table.fields and table.fields.index(name) < len(cells) else ''

    round_value = changes.get('round')
    if round_value is not None and 'round' in table.fields:
        same = [i for i in indexes if cell(i, 'round') == round_value]
        if len(same) > 1:
            raise rounds_log.LogError(f'agent {agent_id!r} has {len(same)} rows with round {round_value} in {log}; '
                                      'delete the duplicate row by hand, then rerun')
        if same:
            return same[0]
        held = cell(indexes[-1], 'round')
        if held:
            raise rounds_log.LogError(
                f'the last row of agent {agent_id!r} in {log} already holds round {held}, not {round_value}, so '
                f'nothing was written; the next run of the agent starts a new row: rerun once it has finished, or '
                f'use --round {held} to change that row; if the round label itself is wrong, fix that cell by hand '
                'in the CSV')
    last = indexes[-1]
    if 'defects_after_approval' in changes and set(changes) <= {'defects_after_approval', 'note'}:
        judged = [i for i in indexes if cell(i, 'verdict')]
        if judged:
            return judged[-1]
        if not rounds_log.is_closed({c: cell(last, c) for c in rounds_log.JUDGMENT_COLUMNS if c in table.fields}):
            raise rounds_log.LogError(
                f'agent {agent_id!r} has no row with a verdict in {log}, so there is no round to record '
                'defects against; nothing was written. Set the verdict of that round first (orion-round '
                f'{agent_id} --round N --verdict ...), then rerun')
    judgment = set(changes) & set(rounds_log.JUDGMENT_COLUMNS)
    open_row = not rounds_log.is_closed({c: cell(last, c) for c in rounds_log.JUDGMENT_COLUMNS if c in table.fields})
    if judgment and open_row and not {'round', 'verdict'} <= set(changes):
        raise rounds_log.LogError(
            f'the last row of agent {agent_id!r} in {log} is still open (no judgment field set), and the next run of '
            'the agent would merge into it; nothing was written. Close it in one command with --round and --verdict '
            f'together, for example: orion-round {agent_id} --round 1 --verdict approved')
    return last


def update(project_dir: Path, agent_id: str, changes: dict) -> Path:
    log = rounds_log.resolve_log(project_dir)
    if not log.is_file():
        raise rounds_log.LogError(f'no rounds log at {log}; the hook creates it when the first worker or reviewer '
                                  'finishes')
    try:
        with rounds_log.locked(log):
            table = rounds_log.Table(rounds_log.read_text(log))
            missing = [c for c in changes if c not in table.fields]
            if missing:
                raise rounds_log.LogError(f'the log header has no column {", ".join(missing)}; add it to the header')
            index = target_index(table, agent_id, changes, log)
            before = list(table.records)
            table.records[index] = rounds_log.updated_record(table, index, changes)
            text = table.text()
            after = rounds_log.split_records(text)
            if len(after) != len(before) or any(a != b for i, (a, b) in enumerate(zip(after, before)) if i != index):
                raise rounds_log.LogError(f'the update would change how the other rows of {log.name} are read, so '
                                          'nothing was written; check the quotes in the rows near that agent id')
            rounds_log.write_atomic(log, text)
    except PermissionError:
        raise rounds_log.LogError(f'{log} {OPEN_ELSEWHERE}') from None
    return log


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        getattr(stream, 'reconfigure')(encoding='utf-8', errors='replace')
    try:
        agent_id, changes = parse(sys.argv[1:] if argv is None else argv)
    except Invalid as exc:
        print(f'orion-round: {exc}', file=sys.stderr)
        return 2
    project_dir = Path(project_lookup.find_project_dir())
    try:
        log = update(project_dir, agent_id, changes)
    except (rounds_log.LogError, OSError) as exc:
        print(f'orion-round: {exc}', file=sys.stderr)
        return 1
    print(f'orion-round: {agent_id} updated in {log.name}: ' + ', '.join(f'{k}={v}' for k, v in changes.items()))
    return 0


if __name__ == '__main__':
    sys.exit(main())
