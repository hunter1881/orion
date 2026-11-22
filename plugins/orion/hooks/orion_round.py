"""orion-round: set the judgment fields of a rounds-log row, found by its agent id.

The measured fields (date, role, model, tokens, minutes, tool uses) are written by the rounds_log hook. This command
fills what only the orchestrator knows:

  orion-round <agent-id> [--stage S] [--round N] [--role R] [--level low|medium|high]
              [--verdict delivered|approved|approved-with-minors|rejected|stopped] [--blocking N] [--major N]
              [--minor N] [--red-green TEXT] [--defects-after-approval N] [--note TEXT] [--mutants D/S]
  orion-round --set-defects <agent-id> N        (a defect found later in an approved stage)

Each option replaces its field: to keep an earlier note, repeat it inside the new --note text.
The log is found as the hook finds it (CLAUDE_PROJECT_DIR, else the current folder; `rounds_log` in
.claude/orion.json). Values are checked against fixed sets; an unknown agent id is refused. The file is rewritten
atomically (temporary file + replace) under the same lock as the hook; every other record stays byte-identical, and
nothing is written if the new text would not read back as the same records.
Exit codes: 0 updated, 1 the log or the row cannot be used, 2 invalid arguments.
"""
import argparse
import os
import re
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I drops the script folder; this one is the plugin's own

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
REPLACE_ATTEMPTS = 40  # with REPLACE_RETRY_S: up to 2 s for a handle held briefly by another process
REPLACE_RETRY_S = 0.05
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
    cells = rounds_log.parse_record(record)
    row = dict(zip(table.fields, cells + [''] * (len(table.fields) - len(cells))))
    row.update(changes)
    newline = '\r\n' if record.endswith('\r\n') else ('\n' if record.endswith('\n') else '')
    extra = cells[len(table.fields):]
    new = rounds_log.encode_row(table.fields + [f'_{i}' for i in range(len(extra))],
                                {**row, **{f'_{i}': v for i, v in enumerate(extra)}}, newline or '\n')
    return new if newline else new[:-1]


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
            index = table.find(agent_id)
            if index is None:
                raise rounds_log.LogError(f'no row with agent id {agent_id!r} in {log}; check the id in the hand-back '
                                          'notice (the hook writes the row when the agent finishes)')
            before = list(table.records)
            table.records[index] = updated_record(table, index, changes)
            text = table.text()
            after = rounds_log.split_records(text)
            if len(after) != len(before) or any(a != b for i, (a, b) in enumerate(zip(after, before)) if i != index):
                raise rounds_log.LogError(f'the update would change how the other rows of {log.name} are read, so '
                                          'nothing was written; check the quotes in the rows near that agent id')
            write_atomic(log, text)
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
    project_dir = Path(os.environ.get('CLAUDE_PROJECT_DIR') or os.getcwd())
    try:
        log = update(project_dir, agent_id, changes)
    except (rounds_log.LogError, OSError) as exc:
        print(f'orion-round: {exc}', file=sys.stderr)
        return 1
    print(f'orion-round: {agent_id} updated in {log.name}: ' + ', '.join(f'{k}={v}' for k, v in changes.items()))
    return 0


if __name__ == '__main__':
    sys.exit(main())
