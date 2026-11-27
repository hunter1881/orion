"""PreToolUse (Write|Edit|MultiEdit|NotebookEdit): per-agent write gate for the plugin's restricted agents.

Allowed folders per agent (relative to a root):
  architecture-reviewer: .claude/agent-memory/architecture-reviewer/, .claude/agent-memory/orion-architecture-reviewer/,
                         .cache/, .tmp/
  researcher:            .tmp/research/
  qa-engineer:           .tmp/qa/, plus NEW spec files (*.spec.ts|js, *.test.ts|js) under a tests/, test/, e2e/ or
                         __tests__/ folder (QA writes regression specs only where the brief names a path; this is the
                         conservative superset of that). An existing file is never writable by QA.
Other agents and the main session pass untouched (the hook keys on `agent_type`, with or without the `orion:` prefix).
Plugin agents cannot carry their own hooks, so this lives in the plugin's hooks.json.

Roots: CLAUDE_PROJECT_DIR, the hook input `cwd` (it follows the session into a git worktree, CLAUDE_PROJECT_DIR does not),
and the top of the git checkout that contains the target, if that checkout is the same repository as a root's
(a linked worktree of the project). A target is allowed when, relative to ANY root, its real path (symlinks and junctions
resolved) is inside an allowed folder. `..` escapes, other roots' folders and anything outside all roots are blocked.

Fail closed for the restricted agents: a missing or non-string path, or no usable root, blocks.
Unreadable hook input passes (exit 0): the agent is unknown, so nothing can be decided; a crashed hook never blocks in Claude Code.
Known gaps (accepted): writes through Bash/PowerShell are not inspected; `cwd` can move when an agent with a shell runs `cd`,
which only moves where its allowed folders are, never lets it write outside them.
"""
import fnmatch
import json
import os
import sys

REVIEWER_DIRS = ('.claude/agent-memory/architecture-reviewer/', '.claude/agent-memory/orion-architecture-reviewer/',
                 '.cache/', '.tmp/')
ALLOWED = {
    'architecture-reviewer': REVIEWER_DIRS,
    'researcher': ('.tmp/research/',),
    'qa-engineer': ('.tmp/qa/',),
}
QA_SPEC_PATTERNS = ('*.spec.ts', '*.spec.js', '*.test.ts', '*.test.js')
QA_SPEC_FOLDERS = ('tests', 'test', 'e2e', '__tests__')


def _norm(p):
    return os.path.normcase(os.path.realpath(p))


def _git_top(path):
    """Nearest ancestor (or self) holding a `.git` file or folder, as a real path; None when there is none."""
    cur = os.path.dirname(path) if not os.path.isdir(path) else path
    while True:
        if os.path.exists(os.path.join(cur, '.git')):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _common_git_dir(top):
    """The shared git directory of a checkout: the `.git` folder, or for a linked worktree the main repository's."""
    try:
        dot = os.path.join(top, '.git')
        if os.path.isfile(dot):
            with open(dot, encoding='utf-8') as f:
                line = f.read().strip()
            if not line.startswith('gitdir:'):
                return None
            gitdir = os.path.join(top, line[len('gitdir:'):].strip())
            common = os.path.join(gitdir, 'commondir')
            if os.path.isfile(common):
                with open(common, encoding='utf-8') as f:
                    return _norm(os.path.join(gitdir, f.read().strip()))
            return _norm(gitdir)
        return _norm(dot)
    except OSError:
        return None


def _rel_inside(root, full):
    """Forward-slash path of `full` relative to `root`, or None when it is not inside."""
    try:
        rel = os.path.relpath(full, root)
    except ValueError:  # another drive
        return None
    rel = rel.replace(os.sep, '/')
    return None if rel == '..' or rel.startswith('../') or os.path.isabs(rel) else rel


def _allowed_rel(agent, rel, full):
    """`rel` and the allowed folders are both lowercase on Windows (normcase) and exact elsewhere."""
    if any(rel.startswith(a) for a in ALLOWED[agent]):
        return True
    if agent == 'qa-engineer' and not os.path.lexists(full):  # a NEW spec only, never an existing file
        parts = rel.split('/')
        return (any(fnmatch.fnmatchcase(parts[-1], p) for p in QA_SPEC_PATTERNS)
                and any(seg in QA_SPEC_FOLDERS for seg in parts[:-1]))
    return False


def is_allowed(agent, path, roots):
    roots = [r for r in roots if r]
    if not roots:
        return False
    candidates = []
    for r in roots:
        full = _norm(os.path.join(r, path))  # absolute `path` ignores the join
        candidates.append((_norm(r), full))
    top_commons = {c for c in (_common_git_dir(t) for t in {_git_top(b) for b, _ in candidates} if t) if c}
    for _, full in list(candidates):
        top = _git_top(full)
        if top and _common_git_dir(top) in top_commons:
            candidates.append((_norm(top), full))
    for base, full in candidates:
        rel = _rel_inside(base, full)
        if rel is not None and _allowed_rel(agent, rel, full):
            return True
    return False


def main():
    try:
        data = json.load(sys.stdin)
        agent = str(data.get('agent_type') or '').split(':')[-1]
    except Exception:
        return 0
    if agent not in ALLOWED:
        return 0
    path = None
    try:  # from here on any odd shape (tool_input not a dict, ...) blocks
        ti = data['tool_input']
        path = ti.get('file_path') or ti.get('notebook_path')
        cwd = data.get('cwd')
        roots = [os.environ.get('CLAUDE_PROJECT_DIR'), cwd if isinstance(cwd, str) else None]
        ok = isinstance(path, str) and bool(path) and is_allowed(agent, path, roots)
    except Exception:
        ok = False
    if ok:
        return 0
    allowed = ', '.join(ALLOWED[agent]) + (', new spec files (*.spec|*.test .ts|.js) under tests/, test/, e2e/ or __tests__/'
                                           if agent == 'qa-engineer' else '')
    print(f'reviewer_write_gate: {agent} may write only under {allowed} (blocked: {path}). '
          f'Report the change in your findings or ask the orchestrator to write it.', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
