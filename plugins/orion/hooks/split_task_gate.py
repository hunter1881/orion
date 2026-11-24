"""PreToolUse gate: a worker assignment must say how the work was split.

Why (decision 2026-11-20): the written rule "split big stages into ~15-minute tasks, each a fresh agent"
(skill `orchestrate-stages`, Task size) was skipped when briefing the faster-render round 2 worker; that one big task
grew to a 216k-token context and cost about US$5.7. A written rule is context, not a lock, so this hook makes the
decision explicit before the launch.

What it checks: an Agent call with `subagent_type` `software-engineer` must contain, at the start of a line, either
  `Task: N of M`  (1 <= N <= M), or
  `Task: single, estimate: <F> files, <M> min, reason: <at least 10 characters>`
(the older `Task: single, reason: ...` is still accepted).
Anything else for that agent is blocked (exit 2) with the fix on stderr. Other agents and tools pass (exit 0).

Size warning (decision 2026-11-24, warn but do not block): a single task with no parseable estimate, or with more than
the budget (default 15 min and 5 files; `task_budget_min` and `task_budget_files` in .claude/orion.json, a bad value
falls back to the default) is still allowed, and the hook prints on stdout, with exit 0:
  {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "<warning>"}}
Per the official hooks documentation, Claude Code wraps `additionalContext` in a system reminder next to the tool result
and the model reads it. `permissionDecision` is deliberately not set, so the user's permission prompts still apply.
`Task: N of M` passes silently.
It cannot judge whether the split is good; it only makes sure the decision was taken. The rounds log shows the cost.

Unreadable input passes (exit 0): this is a process gate, not a data protection, and it must never break a session.
"""
import json
import os
import re
import sys
from pathlib import Path

GATED_AGENTS = {'software-engineer'}
SPLIT = re.compile(r'^\s*Task:\s*(\d{1,6})\s+of\s+(\d{1,6})\b', re.M)
SINGLE = re.compile(r'^\s*Task:\s*single\s*,(?P<rest>[^\n]*)', re.M)
REASON = re.compile(r'\breason:\s*\S.{9,}')
UNIT = r'(?:files?|min(?:ute)?s?)\b'
ESTIMATE = re.compile(r'(?:^|,)\s*estimate:\s*(\d{1,6})\s*(' + UNIT + r')\s*,\s*(\d{1,6})\s*(' + UNIT + r')', re.I)
SETTINGS = Path('.claude') / 'orion.json'
DEFAULT_BUDGET_MIN = 15
DEFAULT_BUDGET_FILES = 5
FIX = ('split_task_gate: the assignment for {agent} does not say how the work was split. Add a line at the start '
       'of a line: "Task: N of M" (one task per family of findings or independent piece, each to a fresh agent), '
       'or "Task: single, estimate: <F> files, <M> min, reason: <why one task is enough>". See skill orchestrate-stages, "Task size".')


def split_ok(prompt: str) -> bool:
    return any(1 <= int(n) <= int(m) for n, m in SPLIT.findall(prompt))


def single_line(prompt: str):
    """The text after `Task: single,` of the first single line that carries a reason, else None."""
    for m in SINGLE.finditer(prompt):
        if REASON.search(m.group('rest')):
            return m.group('rest')
    return None


def budget(project_dir: Path, key: str, default: int) -> int:
    try:
        value = json.loads((project_dir / SETTINGS).read_text(encoding='utf-8')).get(key)
    except (OSError, ValueError, AttributeError):
        return default
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def estimate(rest: str):
    """(files, minutes) from `estimate: <F> files, <M> min` in either order and with min/mins/minutes, else None."""
    m = ESTIMATE.search(rest)
    if not m:
        return None
    by_unit = {('files' if m.group(k + 1).lower().startswith('f') else 'min'): int(m.group(k)) for k in (1, 3)}
    return (by_unit['files'], by_unit['min']) if len(by_unit) == 2 else None


def size_warning(rest: str, max_min: int, max_files: int):
    """A warning text when the single task has no estimate or is above the budget, else None."""
    fix = ('Split it into "Task: N of M" with a fresh agent per piece, or correct the estimate from the touch points '
           '(files to edit and tests to run).')
    m = estimate(rest)
    if not m:
        return ('split_task_gate: this software-engineer assignment is "Task: single" without an estimate. The expected '
                'form is "Task: single, estimate: <F> files, <M> min, reason: <why>" (budget: %d files, %d min). %s'
                % (max_files, max_min, fix))
    files, minutes = m
    over = []
    if files > max_files:
        over.append('%d files (budget %d)' % (files, max_files))
    if minutes > max_min:
        over.append('%d min (budget %d)' % (minutes, max_min))
    if not over:
        return None
    return 'split_task_gate: this "Task: single" estimates %s. %s' % (' and '.join(over), fix)


def main() -> int:
    sys.stderr.reconfigure(encoding='utf-8')
    try:
        payload = json.loads(sys.stdin.read() or '{}')
    except ValueError:
        return 0
    if not isinstance(payload, dict) or not isinstance(payload.get('tool_input') or {}, dict):
        return 0
    tool_input = payload.get('tool_input') or {}
    agent = tool_input.get('subagent_type')
    # Plugin agents are namespaced (orion:software-engineer); match the bare name too.
    if payload.get('tool_name') not in ('Agent', 'Task') or str(agent or '').split(':')[-1] not in GATED_AGENTS:
        return 0
    try:
        return gate(agent, payload, tool_input)
    except Exception:  # fail closed for the gated agent: an unexpected error must not let a launch through
        print(FIX.format(agent=agent), file=sys.stderr)
        return 2


def gate(agent, payload, tool_input) -> int:
    prompt = str(tool_input.get('prompt') or '')
    if split_ok(prompt):
        return 0
    rest = single_line(prompt)
    if rest is not None:
        project_dir = Path(os.environ.get('CLAUDE_PROJECT_DIR') or payload.get('cwd') or '.')
        warning = size_warning(rest, budget(project_dir, 'task_budget_min', DEFAULT_BUDGET_MIN),
                               budget(project_dir, 'task_budget_files', DEFAULT_BUDGET_FILES))
        if warning:
            print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': warning}}))
        return 0
    print(FIX.format(agent=agent), file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
