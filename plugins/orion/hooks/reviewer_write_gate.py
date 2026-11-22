"""PreToolUse (Write|Edit|MultiEdit|NotebookEdit): the architecture-reviewer subagent is read-only on the project.

Allowed for that agent (relative to the project root): its memory folder (.claude/agent-memory/architecture-reviewer/
or the namespaced .claude/agent-memory/orion-architecture-reviewer/), .cache/ and .tmp/
Other agents and the main session pass untouched (the hook keys on `agent_type` from the hook input).
Plugin agents cannot carry their own hooks, so this lives in the plugin's hooks.json.
Known gap: writes through Bash/PowerShell are not inspected.
Unreadable input passes (exit 0).
"""
import json
import os
import sys

ALLOWED = ('.claude/agent-memory/architecture-reviewer/', '.claude/agent-memory/orion-architecture-reviewer/',
           '.cache/', '.tmp/')


def main():
    try:
        data = json.load(sys.stdin)
        agent = str(data.get('agent_type') or '')
        ti = data.get('tool_input') or {}
        path = ti.get('file_path') or ti.get('notebook_path')
        root = os.environ.get('CLAUDE_PROJECT_DIR') or data.get('cwd')
    except Exception:
        return 0
    if agent.split(':')[-1] != 'architecture-reviewer' or not path or not root:
        return 0
    base = os.path.normcase(os.path.realpath(root))
    full = os.path.normcase(os.path.realpath(os.path.join(root, path)))
    rel = os.path.relpath(full, base).replace('\\', '/') if full.startswith(base) else '../'
    if not rel.startswith('../') and any(rel.startswith(a) for a in ALLOWED):
        return 0
    print(f'reviewer_write_gate: the reviewer is read-only. It may write only under {", ".join(ALLOWED)} '
          f'(blocked: {path}). Report the fix in your findings instead of editing.', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
