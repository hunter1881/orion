"""Where the project is, for the commands a person or an agent starts in a shell (orion-run, orion-round).

Hooks receive CLAUDE_PROJECT_DIR from Claude Code; a command started from an agent shell usually does not, so the
current folder was used as is and a run started from `<project>/software` missed the project's `.claude/orion.json`.

`find_project_dir()`:
1. CLAUDE_PROJECT_DIR, when set and not empty, wins (as before).
2. Otherwise the nearest ancestor of the current folder (the folder itself first) that holds `.claude/orion.json`.
   The walk never takes the user's own file `<home>/.claude/orion.json` (the home folder, and ORION_RUN_HOME when it is
   set): a folder whose file is the same file (a link included) is skipped, and the walk stops on reaching home (nothing
   at or above home is ever a project).
3. The walk ends at the first folder that holds `.git` (that folder is still checked), so one checkout never borrows
   the file of the repository around it. One exception: when that folder is a git worktree (`.git` is a FILE) with no
   project file of its own (for example the file is git-ignored, so the worktree has no copy), the main checkout of
   the worktree is checked too: `.git` says `gitdir: <folder>`, that folder holds `commondir`, and when the result is a
   folder named `.git`, its parent is the main checkout. Only files are read (no git process). A submodule has no
   `commondir` and is not changed. Any broken, huge or unreadable `.git` or `commondir` means "no file found".
4. No file found, or an error while walking: the current folder, as before. This includes the home folder itself as the current
   folder: it is returned as is, so the user's own file applies there (it can only make the run stricter).

A file is chosen by existing, not by being valid: an unreadable or malformed nearest file is still the project's file, so
its note is shown instead of silently using a farther one.

Limits: a nested `.claude/orion.json` (a folder below the project with its own file), a nested clone or a submodule
is its own scope: the file above it is not merged in. A link inside the project that points outside it is walked where
it really lives (the real path), so the project above the link is not seen.

Python 3.9+, standard library only.
"""
import os
from pathlib import Path

PROJECT_ENV = 'CLAUDE_PROJECT_DIR'
HOME_ENV = 'ORION_RUN_HOME'
SETTINGS = os.path.join('.claude', 'orion.json')
MAX_POINTER_BYTES = 4096  # a `.git` file or a `commondir` file is one short line


def _homes():
    """The folders whose `.claude/orion.json` is the user's own: ORION_RUN_HOME when set, and the real home.
    A home that cannot be found (no home variable: Path.home() raises RuntimeError) is skipped, the other one stays."""
    homes = []
    candidates = [os.environ.get(HOME_ENV)]
    try:
        candidates.append(str(Path.home()))
    except (RuntimeError, OSError, KeyError):
        pass
    for candidate in candidates:
        if candidate:
            homes.append(os.path.realpath(candidate))
    return homes


def _same(a, b):
    try:
        return os.path.samefile(a, b)
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _read_line(path):
    """The first line of a small text file, or None when it is missing, huge, binary or unreadable."""
    try:
        with open(path, 'rb') as handle:
            data = handle.read(MAX_POINTER_BYTES + 1)
        if len(data) > MAX_POINTER_BYTES or b'\x00' in data:
            return None
        lines = data.decode('utf-8').splitlines()
        return lines[0].strip() if lines else None
    except (OSError, ValueError):
        return None


def _main_checkout(git_file):
    """The main checkout folder of the worktree whose `.git` file is `git_file`, or None (not a worktree, or unreadable)."""
    line = _read_line(git_file)
    if not line or not line.startswith('gitdir:'):
        return None
    gitdir_text = line[len('gitdir:'):].strip()
    if not gitdir_text:
        return None
    gitdir = os.path.join(os.path.dirname(git_file), gitdir_text)  # an absolute text wins over the join
    common_text = _read_line(os.path.join(gitdir, 'commondir'))
    if not common_text:
        return None  # a submodule (or a broken pointer): not a worktree
    common = os.path.realpath(os.path.join(gitdir, common_text))
    if os.path.normcase(os.path.basename(common)) != os.path.normcase('.git') or not os.path.isdir(common):
        return None
    return os.path.dirname(common)


def _has_project_file(folder, user_files):
    candidate = os.path.join(folder, SETTINGS)
    return os.path.isfile(candidate) and not any(os.path.exists(u) and _same(candidate, u) for u in user_files)


def _nearest_with_file(start, homes):
    """The nearest folder from `start` upward that holds a project file, or None."""
    user_files = [os.path.join(home, SETTINGS) for home in homes]
    folder = os.path.abspath(start)
    while True:
        if any(_same(folder, home) for home in homes):
            return None  # the home folder is never a project folder here: its file is the user's own
        if _has_project_file(folder, user_files):
            return folder
        git = os.path.join(folder, '.git')
        if os.path.lexists(git):  # the root of this checkout: stop here
            if os.path.isfile(git):
                main = _main_checkout(git)
                if main and not any(_same(main, home) for home in homes) and _has_project_file(main, user_files):
                    return main
            return None
        parent = os.path.dirname(folder)
        if parent == folder:
            return None
        folder = parent


def find_project_dir():
    """The project folder as a str: see the module docstring. A failure while walking gives the current folder. Only a
    current folder that cannot be read (deleted, on POSIX) raises OSError: orion-run then falls back to serial mode."""
    given = os.environ.get(PROJECT_ENV)
    if given:
        return given
    cwd = os.getcwd()
    try:
        # the real path, so a link or junction as the current folder is walked where it really lives
        found = _nearest_with_file(os.path.realpath(cwd), _homes())
    except (OSError, ValueError):
        found = None
    return found or cwd
