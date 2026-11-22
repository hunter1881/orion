"""PreToolUse gate: a worker assignment must say how the work was split.

Why (decision 2026-11-20): the written rule "split big stages into ~15-minute tasks, each a fresh agent"
(skill `orchestrate-stages`, Task size) was skipped when briefing the faster-render round 2 worker; that one big task
grew to a 216k-token context and cost about US$5.7. A written rule is context, not a lock, so this hook makes the
decision explicit before the launch.

What it checks: an Agent call with `subagent_type` `software-engineer` must contain, at the start of a line, either
  `Task: N of M`  (1 <= N <= M), or
  `Task: single, reason: <at least 10 characters>`.
Anything else for that agent is blocked (exit 2) with the fix on stderr. Other agents and tools pass (exit 0).
It cannot judge whether the split is good; it only makes sure the decision was taken. The rounds log shows the cost.

Unreadable input passes (exit 0): this is a process gate, not a data protection, and it must never break a session.
"""
import json
import re
import sys

GATED_AGENTS = {'software-engineer'}
SPLIT = re.compile(r'^\s*Task:\s*(\d+)\s+of\s+(\d+)\b', re.M)
SINGLE = re.compile(r'^\s*Task:\s*single,\s*reason:\s*(\S.{9,})', re.M)
FIX = ('split_task_gate: the assignment for {agent} does not say how the work was split. Add a line at the start '
       'of a line: "Task: N of M" (one task per family of findings or independent piece, each to a fresh agent), '
       'or "Task: single, reason: <why one task is enough>". See skill orchestrate-stages, "Task size".')


def declared(prompt: str) -> bool:
    for n, m in SPLIT.findall(prompt):
        if 1 <= int(n) <= int(m):
            return True
    return bool(SINGLE.search(prompt))


def main() -> int:
    sys.stderr.reconfigure(encoding='utf-8')
    try:
        payload = json.loads(sys.stdin.read() or '{}')
    except ValueError:
        return 0
    tool_input = payload.get('tool_input') or {}
    agent = tool_input.get('subagent_type')
    # Plugin agents are namespaced (orion:software-engineer); match the bare name too.
    if payload.get('tool_name') not in ('Agent', 'Task') or str(agent or '').split(':')[-1] not in GATED_AGENTS:
        return 0
    if declared(str(tool_input.get('prompt') or '')):
        return 0
    print(FIX.format(agent=agent), file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
