"""PostToolUse (Skill|Agent|Task): log process events for monitoring.

Appends one JSON line per event to ~/.claude/state/orion-usage.jsonl (outside the repo, never committed):
time, project, session, who (main or subagent type), event (skill | agent) and its details.
`monitor.py` reads the log. Commits and pushes are not watched: they belong to each environment's own rules.
Log-only: always exit 0.
"""
import json
import os
import sys
import time

LOG = os.path.join(os.path.expanduser('~'), '.claude', 'state', 'orion-usage.jsonl')


def main():
    try:
        d = json.load(sys.stdin)
        tool = d.get('tool_name') or ''
        ti = d.get('tool_input') or {}
        row = {'t': time.strftime('%Y-%m-%dT%H:%M:%S'), 'project': os.environ.get('CLAUDE_PROJECT_DIR') or d.get('cwd'),
               'session': d.get('session_id'), 'who': d.get('agent_type') or 'main'}
        if tool == 'Skill':
            row.update(event='skill', name=ti.get('skill'))
        elif tool in ('Agent', 'Task'):
            row.update(event='agent', name=ti.get('subagent_type'), model=ti.get('model'),
                       task_line=next((l.strip() for l in str(ti.get('prompt', '')).splitlines()
                                       if l.strip().startswith('Task:')), None))
        else:
            return 0
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, 'a', encoding='utf-8') as f:
            f.write(json.dumps(row) + '\n')
    except Exception:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
