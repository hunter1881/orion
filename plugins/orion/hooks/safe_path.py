"""Shared checks for a hook that appends to a file under the project: where the write really lands.

Used by rounds_log.py (the rounds log) and split_task_gate.py (the brief-lint log), so both apply the same rules.
A link in the destination or in a parent folder can send the write elsewhere, and a hard link aliases another file.
"""
import os


def inside(path, root) -> bool:
    """True when the canonical path of `path` is `root` or below it (links and junctions resolved)."""
    real, base = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(root))
    try:
        return os.path.commonpath([real, base]) == base
    except ValueError:  # different drives
        return False


def file_defect(path):
    """None when `path` does not exist yet or is a regular file with a single hard link; else ('not_regular', 0) or
    ('hardlinked', link count)."""
    if not (os.path.exists(path) or os.path.islink(path)):
        return None
    st = os.stat(path)
    if not os.path.isfile(path):
        return ('not_regular', 0)
    if st.st_nlink > 1:
        return ('hardlinked', st.st_nlink)
    return None


def plain_target(path, root) -> bool:
    """True when appending to `path` writes exactly `path` inside `root`: no link at the destination or in a parent
    (the canonical path equals the plain one), and the file, if it exists, is regular with a single hard link."""
    if not inside(path, root):
        return False
    plain = os.path.join(os.path.realpath(root), os.path.relpath(os.path.abspath(path), os.path.abspath(root)))
    if os.path.normcase(os.path.realpath(path)) != os.path.normcase(os.path.normpath(plain)):
        return False
    try:
        return file_defect(path) is None
    except OSError:
        return False
