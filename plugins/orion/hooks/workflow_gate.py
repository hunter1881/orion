"""PreToolUse hook on Workflow: ask the user before a workflow that runs Orion's worker.

Why (2026-12-21): agents started by the `Workflow` tool never pass the PreToolUse `Agent` hooks, so the brief check of
split_task_gate (Risk, Tests and Task lines) does not see them.

What it checks, for a name of split_task_gate.GATED_AGENTS written as a complete quoted string (single, double or
backtick quotes, with or without a `plugin:` prefix):
  - the script that will run: the `scriptPath` file when given (it takes precedence), else `script` and the saved
    workflow `name` (`.claude/workflows/*.js` from the working folder up to the repository root, then of the project,
    then of the user; matched by file name or by its `meta` name; the closest folder with a match wins);
  - every string value in `args` (a value that is the name itself counts too).
On a hit it prints, with exit 0:
  {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask", "permissionDecisionReason": "..."}}
It never denies, and on any internal error, unreadable or oversized file it prints nothing.

It is a text match, not a JavaScript parser. It does not see: names built at runtime (concatenation, variables read
from files or agents), workflows started by a nested `workflow()` call, plugin or built-in workflows called by `name`,
and script paths on a network share (not opened on purpose). A quoted worker name in a comment asks too.
"""
import json
import os
import re
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the launcher runs with -I: sibling modules are not on the path
from split_task_gate import GATED_AGENTS  # noqa: E402

MAX_BYTES = 1024 * 1024  # a larger file is not read
MAX_FILES = 200  # saved workflows looked at per folder
WORKER = r'(?:[\w.-]+:)?(?:%s)' % '|'.join(map(re.escape, sorted(GATED_AGENTS)))
QUOTED = re.compile(r'''(['"`])%s\1''' % WORKER)
BARE = re.compile(WORKER)
META_NAME = re.compile(r'''\bname['"]?\s*:\s*(['"`])(.*?)\1''')  # `meta` comes first, so its name is the first one
REASON = ('workflow_gate: this workflow would run Orion\'s %s worker without the brief check (the Risk, Tests and Task '
          'lines). The normal way to launch it is the Agent tool. Allow only if you want the workflow to run it anyway.'
          % ', '.join(sorted(GATED_AGENTS)))


def read_capped(path: Path):
    """The text of a regular file of at most MAX_BYTES, else None."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):  # a device or pipe could block the read
            return None
        with open(path, 'rb') as f:
            data = f.read(MAX_BYTES + 1)
    except (OSError, ValueError):
        return None
    return None if len(data) > MAX_BYTES else data.decode('utf-8', errors='replace')


def workflow_dirs(cwd: Path, project: Path) -> list:
    """Saved-workflow folders, closest first: cwd up to the repository root, the project, the user."""
    chain = [cwd, *cwd.parents]
    root = next((i for i, d in enumerate(chain) if (d / '.git').exists()), 0)
    folders = [d / '.claude' / 'workflows' for d in chain[:root + 1] + [project]]
    config = os.environ.get('CLAUDE_CONFIG_DIR')
    folders.append((Path(config) if config else Path.home() / '.claude') / 'workflows')
    return folders


def saved_scripts(name: str, cwd: Path, project: Path) -> list:
    """The texts of the saved workflows called `name`. `name` is only compared, never used to build a path."""
    for folder in workflow_dirs(cwd, project):
        found = []
        for path in sorted(folder.glob('*.js'))[:MAX_FILES]:
            text = read_capped(path)
            if text is None:
                continue
            meta = META_NAME.search(text)
            if path.stem == name or (meta and meta.group(2) == name):
                found.append(text)
        if found:
            return found
    return []


def arg_strings(value):
    """Every string value inside `args`, without recursion."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def names_worker(tool_input: dict, cwd: Path, project: Path) -> bool:
    if any(BARE.fullmatch(s) or QUOTED.search(s) for s in arg_strings(tool_input.get('args'))):
        return True
    script_path = tool_input.get('scriptPath')
    if isinstance(script_path, str) and script_path:
        if script_path.replace('\\', '/').startswith('//'):  # opening a network path would contact that host
            return False
        texts = [read_capped(cwd / script_path)]
    else:
        texts = [tool_input.get('script')]
        name = tool_input.get('name')
        if isinstance(name, str) and name:
            texts.extend(saved_scripts(name, cwd, project))
    return any(isinstance(t, str) and QUOTED.search(t) for t in texts)


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode('utf-8') or '{}')  # -I would decode with the code page
        if payload.get('tool_name') != 'Workflow' or not isinstance(payload.get('tool_input'), dict):
            return 0
        cwd = Path(payload.get('cwd') or '.').absolute()
        project = Path(os.environ.get('CLAUDE_PROJECT_DIR') or cwd)
        if names_worker(payload['tool_input'], cwd, project):
            print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'ask',
                                                     'permissionDecisionReason': REASON}}))
    except Exception:  # fail safe: never deny, never break the call
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
