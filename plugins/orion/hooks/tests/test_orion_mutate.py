"""The orion-mutate CLI (hooks/orion_mutate.py, bin/orion-mutate*).

Guards, each against a tiny git repository built in tmp_path:
  * only lines added or changed since --base are mutated; untracked Python files count as fully new;
  * at most --per-line mutants per line, operators taken in priority order; arid lines are skipped;
  * a weak test lets a mutant survive (reported as file:line operator before -> after); a strong one kills it;
  * a timeout counts as killed; a red baseline stops the run (exit 1); an unsupported language is said clearly;
  * the project stays byte-identical and no temp folder is left;
  * parallel jobs (--jobs) and the total cap (--max-mutants), see the second threat table at the end;
  * threat table, one test per row: junction/symlink/hard link in the project and in the copy, temp folder inside
    the project, bad or option-like --base, --json over an existing file, read-only and locked files, an interrupted
    run, deleting a folder that is not ours.
Scripts run as processes (python -I), as the wrapper runs them.
"""
import ctypes
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[2]
TOOL = PLUGIN / 'hooks' / 'orion_mutate.py'
sys.path.insert(0, str(PLUGIN / 'hooks'))
import orion_mutate as om  # noqa: E402

GIT = ['git', '-c', 'user.email=t@t', '-c', 'user.name=t']

MODULE_V1 = '''def clamp(value, low, high):
    if value < low:
        return low
    return value
'''
STRONG_TEST = '''from calc import clamp


def test_clamp():
    assert clamp(5, 5, 9) == 5
    assert clamp(1, 5, 9) == 5
    assert clamp(7, 5, 9) == 7
'''
WEAK_TEST = '''from calc import clamp


def test_clamp():
    assert clamp(1, 5, 9) == 5
'''


def run_git(cwd, *args):
    subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True)


def make_repo(tmp_path, module=MODULE_V1, test=STRONG_TEST, name='proj'):
    repo = tmp_path / name
    (repo / 'tests').mkdir(parents=True)
    (repo / 'calc.py').write_text(module, encoding='utf-8')
    (repo / 'tests' / 'test_calc.py').write_text(test, encoding='utf-8')
    run_git(repo, 'init', '-q')
    run_git(repo, 'add', '-A')
    run_git(repo, 'commit', '-q', '-m', 'base')
    return repo


def mutate(repo, tmp_path, *args, base='HEAD', temp=None, env_extra=None):
    temp = temp or tmp_path / 'tmpdir'
    temp.mkdir(exist_ok=True)
    env = dict(os.environ, TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp), **(env_extra or {}))
    return subprocess.run([sys.executable, '-I', str(TOOL), '--base', base, *args], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=300)


def summary(out):
    line = next(l for l in out.splitlines() if l.startswith('mutants='))
    return dict(part.split('=') for part in line.split())


def tree_hash(root):
    digest = hashlib.sha256()
    for path in sorted(p for p in Path(root).rglob('*') if p.is_file() and '.git' not in p.parts):
        digest.update(str(path.relative_to(root)).encode() + path.read_bytes())
    return digest.hexdigest()


def leftovers(temp):
    return [p.name for p in Path(temp).iterdir()]


def make_junction(link, target):
    if os.name == 'nt':
        done = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)], capture_output=True)
        if done.returncode != 0:
            pytest.skip('cannot create a junction here')
    else:
        try:
            os.symlink(target, link, target_is_directory=True)
        except OSError:
            pytest.skip('cannot create a symlink here')


# ------------------------------------------------------------------------------------------------ behavior

def test_only_changed_lines_are_mutated(tmp_path):
    base = 'def a(x):\n    return x < 1\n\n\ndef b(x):\n    return x > 2\n'
    test = 'from calc import a, b\n\n\ndef test_ab():\n    assert a(0) and b(3)\n'
    repo = make_repo(tmp_path, module=base, test=test)
    (repo / 'calc.py').write_text(base.replace('x > 2', 'x >= 2'))
    detail = tmp_path / 'r.json'
    out = mutate(repo, tmp_path, '--json', str(detail))
    assert out.returncode == 0, out.stderr
    lines = {m['line'] for m in json.loads(detail.read_text())['details']}
    assert lines == {6}


def test_untracked_python_file_is_fully_new(tmp_path):
    repo = make_repo(tmp_path)
    (repo / 'fresh.py').write_text('def f(x):\n    return x == 3\n')
    (repo / 'tests' / 'test_fresh.py').write_text('from fresh import f\n\n\ndef test_f():\n    assert f(3)\n')
    out = mutate(repo, tmp_path).stdout
    assert summary(out)['mutants'] != '0'


def test_per_line_cap_and_operator_priority(tmp_path):
    repo = make_repo(tmp_path, module='X = 1\n')
    (repo / 'calc.py').write_text('def f(a, b):\n    return a + 1 < b and a\n')
    (repo / 'tests' / 'test_calc.py').write_text('from calc import f\n\n\ndef test_f():\n    assert f(1, 5) == 1\n')
    detail = tmp_path / 'r.json'
    mutate(repo, tmp_path, '--per-line', '2', '--json', str(detail))
    ops = [m['operator'] for m in json.loads(detail.read_text())['details'] if m['line'] == 2]
    assert ops == ['comparison', 'boolean']  # priority order, cap of 2
    mutate(repo, tmp_path, '--per-line', '1', '--json', str(tmp_path / 'r1.json'))
    ops1 = [m['operator'] for m in json.loads((tmp_path / 'r1.json').read_text())['details'] if m['line'] == 2]
    assert ops1 == ['comparison']


def test_per_line_default_comes_from_settings(tmp_path):
    repo = make_repo(tmp_path, module='X = 1\n')
    (repo / '.claude').mkdir()
    (repo / '.claude' / 'orion.json').write_text('{"mutants_per_line": 1}')
    (repo / 'calc.py').write_text('def f(a, b):\n    return a + 1 < b and a\n')
    (repo / 'tests' / 'test_calc.py').write_text('from calc import f\n\n\ndef test_f():\n    assert f(1, 5) == 1\n')
    mutate(repo, tmp_path, '--json', str(tmp_path / 'r.json'))
    assert len(json.loads((tmp_path / 'r.json').read_text())['details']) == 1


def test_arid_lines_are_skipped(tmp_path):
    repo = make_repo(tmp_path, module='X = 1\n', test='from calc import f\n\n\ndef test_f():\n    assert f(1) == "1"\n')
    (repo / 'calc.py').write_text(
        '"""Docstring 1 < 2."""\nimport os\nimport logging\nlog = logging.getLogger("x")\n\n\n'
        'def f(a):\n    """Doc."""\n    print(a < 1)\n    log.info("n=%s", a + 1)\n    return f"{a}"  # 1 < 2\n')
    detail = tmp_path / 'r.json'
    out = mutate(repo, tmp_path, '--json', str(detail))
    assert out.returncode == 0, out.stderr
    found = [(m['line'], m['operator']) for m in json.loads(detail.read_text())['details']]
    assert found == [(11, 'return')], found  # only the return value; docstrings, imports, print, log, comment: none


def test_weak_test_lets_mutant_survive_and_strong_kills(tmp_path):
    base = 'def is_adult(age):\n    return True\n'
    weak = 'from calc import is_adult\n\n\ndef test_adult():\n    assert is_adult(30)\n'
    strong = weak + '    assert is_adult(18)\n    assert not is_adult(17)\n'
    repo = make_repo(tmp_path, module=base, test=weak)
    (repo / 'calc.py').write_text('def is_adult(age):\n    if age < 18:\n        return False\n    return True\n')
    out = mutate(repo, tmp_path, '--per-line', '1')
    assert out.returncode == 0, out.stderr
    assert summary(out.stdout)['survived'] != '0'
    assert 'calc.py:2 comparison < -> <=' in out.stdout
    (repo / 'tests' / 'test_calc.py').write_text(strong)
    out = mutate(repo, tmp_path, '--per-line', '1').stdout
    assert summary(out)['survived'] == '0' and int(summary(out)['killed']) >= 1


def test_timeout_counts_as_killed(tmp_path):
    repo = make_repo(tmp_path, module='def down(n):\n    return n\n',
                     test='from calc import down\n\n\ndef test_down():\n    assert down(3) == 0\n')
    (repo / 'calc.py').write_text('def down(n):\n    while n > 0:\n        n -= 1\n    return n\n')
    out = mutate(repo, tmp_path, '--per-line', '1', '--min-timeout', '2', '--timeout-factor', '0.1').stdout
    stats = summary(out)
    assert int(stats['timeout']) >= 1 and stats['survived'] == '0'


def test_red_baseline_stops_the_run(tmp_path):
    repo = make_repo(tmp_path, test='from calc import clamp\n\n\ndef test_bad():\n    assert clamp(1, 5, 9) == 99\n')
    (repo / 'calc.py').write_text(MODULE_V1 + '\n\nY = 2 < 3\n')
    done = mutate(repo, tmp_path)
    assert done.returncode == 1 and 'baseline is not green' in done.stderr
    assert 'mutants=' not in done.stdout


def test_unsupported_language_is_said_clearly(tmp_path):
    repo = make_repo(tmp_path)
    (repo / 'app.js').write_text('if (a < b) { run(); }\n')
    done = mutate(repo, tmp_path)
    assert done.returncode == 0
    assert 'language not supported' in done.stdout and '.js' in done.stdout
    assert summary(done.stdout)['mutants'] == '0'


def test_language_without_an_engine_is_said_clearly(tmp_path):
    repo = make_repo(tmp_path)
    (repo / 'app.go').write_text('package main\n')
    done = mutate(repo, tmp_path)
    assert done.returncode == 0
    assert 'language not supported' in done.stdout and '.go' in done.stdout
    assert summary(done.stdout)['mutants'] == '0'


def test_project_is_byte_identical_and_no_temp_left(tmp_path):
    repo = make_repo(tmp_path, test=WEAK_TEST)
    (repo / 'calc.py').write_text(MODULE_V1.replace('value < low', 'value <= low'))
    before = tree_hash(repo)
    status = subprocess.run(['git', 'status', '--porcelain'], cwd=repo, capture_output=True, text=True).stdout
    temp = tmp_path / 'tmpdir'
    done = mutate(repo, tmp_path, temp=temp)
    assert done.returncode == 0
    assert tree_hash(repo) == before
    assert subprocess.run(['git', 'status', '--porcelain'], cwd=repo, capture_output=True,
                          text=True).stdout == status
    assert leftovers(temp) == []


# ------------------------------------------------------------------------------------------------ threat table

def test_junction_in_project_is_not_followed_or_copied(tmp_path):
    """Row: junction/symlink inside the project pointing outside. Asset: the target's files."""
    outside = tmp_path / 'outside'
    outside.mkdir()
    sentinel = outside / 'precious.txt'
    sentinel.write_text('keep')
    repo = make_repo(tmp_path, test=WEAK_TEST)
    make_junction(repo / 'link', outside)
    (repo / 'calc.py').write_text(MODULE_V1.replace('value < low', 'value <= low'))
    temp = tmp_path / 'tmpdir'
    done = mutate(repo, tmp_path, temp=temp)
    assert done.returncode == 0
    assert sentinel.read_text() == 'keep' and [p.name for p in outside.iterdir()] == ['precious.txt']
    assert leftovers(temp) == []
    assert (repo / 'link').exists()


def test_safe_rmtree_never_follows_a_junction_or_symlink(tmp_path):
    """Row: a link inside the folder being deleted (the worktree trap). Asset: the files behind the link."""
    outside = tmp_path / 'outside'
    (outside / 'deep').mkdir(parents=True)
    (outside / 'deep' / 'precious.txt').write_text('keep')
    victim = tmp_path / 'victim'
    (victim / 'sub').mkdir(parents=True)
    (victim / 'sub' / 'f.txt').write_text('x')
    make_junction(victim / 'sub' / 'link', outside)
    om.safe_rmtree(victim)
    assert not victim.exists()
    assert (outside / 'deep' / 'precious.txt').read_text() == 'keep'


def test_safe_rmtree_removes_a_file_symlink_not_its_target(tmp_path):
    target = tmp_path / 'target.txt'
    target.write_text('keep')
    victim = tmp_path / 'victim'
    victim.mkdir()
    try:
        os.symlink(target, victim / 'l.txt')
    except OSError:
        pytest.skip('cannot create a symlink here')
    om.safe_rmtree(victim)
    assert not victim.exists() and target.read_text() == 'keep'


def test_safe_rmtree_on_a_link_itself_removes_only_the_link(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'precious.txt').write_text('keep')
    link = tmp_path / 'link'
    make_junction(link, outside)
    om.safe_rmtree(link)
    assert not link.exists() and (outside / 'precious.txt').read_text() == 'keep'


def test_hard_link_in_project_is_never_written_through(tmp_path):
    """Row: a hard link to a project file. The copy is a new file, so mutating it cannot change the other name."""
    repo = make_repo(tmp_path, test=WEAK_TEST)
    twin = tmp_path / 'twin.py'
    try:
        os.link(repo / 'calc.py', twin)
    except OSError:
        pytest.skip('cannot create a hard link here')
    (repo / 'calc.py').write_text(MODULE_V1.replace('value < low', 'value <= low'))
    content = (repo / 'calc.py').read_bytes()
    mutate(repo, tmp_path)
    assert (repo / 'calc.py').read_bytes() == content and twin.read_bytes() == content


def test_temp_folder_inside_the_project_is_refused(tmp_path):
    """Row: TMPDIR/TEMP points inside the project (a copy into itself, then a delete of project paths)."""
    repo = make_repo(tmp_path, test=WEAK_TEST)
    (repo / 'calc.py').write_text(MODULE_V1.replace('value < low', 'value <= low'))
    inner = repo / 'scratch'
    before = tree_hash(repo)
    done = mutate(repo, tmp_path, temp=inner)
    assert done.returncode == 2 and 'overlaps the project' in done.stderr
    assert (repo / 'calc.py').read_text().count('<=') == 1 and leftovers(inner) == []


def test_project_inside_the_temp_folder_is_refused(tmp_path):
    """Row: the project lives under TMPDIR; the work folder is a sibling, never an ancestor of the project."""
    temp = tmp_path / 'tmpdir'
    temp.mkdir()
    repo = make_repo(temp, test=WEAK_TEST)
    (repo / 'calc.py').write_text(MODULE_V1.replace('value < low', 'value <= low'))
    done = mutate(repo, tmp_path, temp=temp)
    assert done.returncode == 0
    assert sorted(leftovers(temp)) == ['proj']
    assert (repo / 'calc.py').exists()


@pytest.mark.parametrize('base', ['--exec=evil', '-x', '../outside', 'no-such-ref'])
def test_bad_or_option_like_base_is_rejected_without_side_effects(tmp_path, base):
    """Row: --base is an option, a relative path or an unknown ref."""
    repo = make_repo(tmp_path)
    temp = tmp_path / 'tmpdir'
    before = tree_hash(repo)
    done = subprocess.run([sys.executable, '-I', str(TOOL), '--base=' + base], cwd=repo, capture_output=True,
                          text=True, env=dict(os.environ, TMPDIR=str(temp), TEMP=str(temp)))
    assert done.returncode == 2 and 'not a commit' in done.stderr
    assert tree_hash(repo) == before and not temp.exists()


def test_json_never_overwrites_an_existing_file(tmp_path):
    """Row: --json points at an existing file (any file the user can write)."""
    repo = make_repo(tmp_path)
    victim = tmp_path / 'victim.txt'
    victim.write_text('keep')
    done = mutate(repo, tmp_path, '--json', str(victim))
    assert done.returncode == 2 and victim.read_text() == 'keep'


def test_read_only_file_in_the_copy_is_removed(tmp_path):
    """Row: read-only file inside the folder being deleted."""
    victim = tmp_path / 'victim'
    victim.mkdir()
    locked = victim / 'ro.txt'
    locked.write_text('x')
    os.chmod(locked, 0o444)
    om.safe_rmtree(victim)
    assert not victim.exists()


@pytest.mark.skipif(os.name != 'nt', reason='an open file blocks deletion only on Windows')
def test_locked_file_is_reported_not_fatal_and_nothing_else_is_touched(tmp_path, monkeypatch, capsys):
    """Row: a file held open by another program on Windows. The run keeps its result and names the leftover."""
    monkeypatch.setattr(om, 'REMOVE_ATTEMPTS', 2)
    monkeypatch.setattr(om, 'REMOVE_RETRY_S', 0.01)
    monkeypatch.setattr(om.tempfile, 'tempdir', str(tmp_path))
    root = tmp_path / 'proj'
    root.mkdir()
    work, _ = om.create_work(root)
    held = work / 'held.txt'
    held.write_text('x')
    with open(held, 'rb'):
        assert om.remove_work(work, root) is False
    assert 'could not remove the temp copy' in capsys.readouterr().err
    assert root.exists()
    assert om.remove_work(work, root) is True and not work.exists()


def test_interrupted_run_removes_the_partial_copy(tmp_path, monkeypatch):
    """Row: Ctrl-C (or an exception) in the middle of a run; the copy made so far is still deleted."""
    repo = make_repo(tmp_path, test=WEAK_TEST)
    (repo / 'calc.py').write_text(MODULE_V1.replace('value < low', 'value <= low'))
    temp = tmp_path / 'tmpdir'
    temp.mkdir()
    monkeypatch.setattr(om.tempfile, 'tempdir', str(temp))
    monkeypatch.chdir(repo)

    def boom(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(om, 'run_command', boom)
    with pytest.raises(KeyboardInterrupt):
        om.main(['--base', 'HEAD'])
    assert leftovers(temp) == []
    assert (repo / 'calc.py').read_text().count('<=') == 1


def test_remove_work_refuses_a_folder_that_is_not_ours(tmp_path, monkeypatch, capsys):
    """Row: a wrong path reaches the delete (the project, a sibling, a folder without our marker)."""
    monkeypatch.setattr(om.tempfile, 'tempdir', str(tmp_path))
    root = tmp_path / 'proj'
    root.mkdir()
    (root / 'data.txt').write_text('keep')
    assert om.remove_work(root, root) is False
    unmarked = tmp_path / (om.WORK_PREFIX + 'abc')
    unmarked.mkdir()
    (unmarked / 'data.txt').write_text('keep')
    assert om.remove_work(unmarked, root) is False
    elsewhere = tmp_path / 'sub'
    elsewhere.mkdir()
    marked = elsewhere / (om.WORK_PREFIX + 'abc')
    marked.mkdir()
    (marked / om.WORK_MARKER).write_bytes(b'')
    assert om.remove_work(marked, root) is False  # not directly inside the temp folder
    assert (root / 'data.txt').exists() and (unmarked / 'data.txt').exists() and marked.exists()
    assert capsys.readouterr().err.count('not deleting') == 3


def test_stale_copy_of_an_earlier_killed_run_is_never_touched(tmp_path):
    """Row: a copy left by a killed run. This run deletes only the folder it created."""
    repo = make_repo(tmp_path, test=WEAK_TEST)
    (repo / 'calc.py').write_text(MODULE_V1.replace('value < low', 'value <= low'))
    temp = tmp_path / 'tmpdir'
    temp.mkdir()
    stale = temp / 'orion-mutate-stale'
    stale.mkdir()
    (stale / 'x.txt').write_text('old')
    mutate(repo, tmp_path, temp=temp)
    assert (stale / 'x.txt').read_text() == 'old'


def test_wrapper_scripts_exist_with_lf_endings():
    sh = (PLUGIN / 'bin' / 'orion-mutate').read_bytes()
    assert b'\r' not in sh and b'orion_mutate.py' in sh
    assert b'orion_mutate.py' in (PLUGIN / 'bin' / 'orion-mutate.cmd').read_bytes()


# ------------------------------------------------------------------------------------------------ round 1 fixes

def commit_all(repo, message='b'):
    run_git(repo, 'add', '-A')
    run_git(repo, 'commit', '-q', '-m', message)


def make_nested_repo(tmp_path):
    """Package under sub/src/pkg whose test writes next to the module it imports (goldens, caches)."""
    repo = tmp_path / 'proj'
    pkg = repo / 'sub' / 'src' / 'pkg'
    pkg.mkdir(parents=True)
    (repo / 'sub' / 'tests').mkdir()
    (pkg / '__init__.py').write_text('')
    (pkg / 'calc.py').write_text('def clamp(v, lo):\n    return 0\n')
    (repo / 'sub' / 'tests' / 'test_calc.py').write_text(
        'import pathlib\nfrom pkg import calc\n\n\ndef test_clamp():\n'
        '    (pathlib.Path(calc.__file__).parent / "cache.txt").write_text("x")\n'
        '    assert calc.clamp(1, 5) == 5\n    assert calc.clamp(7, 5) == 7\n')
    (repo / '.gitignore').write_text('cache.txt\n')
    run_git(repo, 'init', '-q')
    commit_all(repo)
    (pkg / 'calc.py').write_text('def clamp(v, lo):\n    if v < lo:\n        return lo\n    return v\n')
    return repo, pkg


def test_nested_src_layout_imports_the_copy_not_the_project(tmp_path):
    """Blocker: a package under sub/src reached through the user's PYTHONPATH (or an editable install)."""
    repo, pkg = make_nested_repo(tmp_path)
    before = tree_hash(repo)
    done = mutate(repo, tmp_path, env_extra={'PYTHONPATH': str(repo / 'sub' / 'src')})
    assert done.returncode == 0, done.stderr
    assert not (pkg / 'cache.txt').exists(), 'PROJECT WRITTEN BY THE TESTS'
    assert tree_hash(repo) == before, 'PROJECT CHANGED'
    survivors = [l for l in done.stdout.splitlines() if l.startswith('sub/src/pkg/calc.py')]
    # clamp(v == lo) returns lo == v: the `<` -> `<=` mutant is equivalent, every other one must be killed
    assert len(survivors) == 1 and 'comparison < -> <=' in survivors[0], 'FALSE SURVIVORS FROM THE PROJECT IMPORT'


def test_canary_stops_when_the_tests_import_the_project(tmp_path):
    """Blocker: tests that import the project by an absolute path make every mutant meaningless: exit 2."""
    repo = make_repo(tmp_path, test='')
    (repo / 'tests' / 'test_calc.py').write_text(
        'import os, sys\nsys.path.insert(0, os.environ["PROJECT_DIR"])\nfrom calc import clamp\n\n\n'
        'def test_clamp():\n    assert clamp(1, 5, 9) == 5\n')
    (repo / 'calc.py').write_text(MODULE_V1 + '\n\nZ = 1\n')
    done = mutate(repo, tmp_path, env_extra={'PROJECT_DIR': str(repo)})
    assert done.returncode == 2 and 'import the project, not the copy' in done.stderr, 'CANARY MISSING'
    assert 'mutants=' not in done.stdout


SCRIPT_V0 = '''import sys


def clamp(value, low):
    return 0


def main():
    return 0


if __name__ == '__main__':
    sys.exit(main())
'''
SCRIPT_V1 = '''import sys


def clamp(value, low):
    if value < low:
        return low
    return value


def main():
    print(clamp(1, 5))
    return 0


if __name__ == '__main__':
    sys.exit(main())
'''
SCRIPT_TEST = '''import subprocess
import sys
from pathlib import Path


def test_script_prints_the_clamped_value():
    script = Path(__file__).resolve().parents[1] / 'tool.py'
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
    assert done.returncode == 0 and done.stdout.strip() == '5'
'''


def make_script_repo(tmp_path, final):
    repo = make_repo(tmp_path, module=SCRIPT_V0, test=SCRIPT_TEST)
    (repo / 'tool.py').write_text(SCRIPT_V0, encoding='utf-8')
    run_git(repo, 'add', '-A')
    run_git(repo, 'commit', '-q', '-m', 'script')
    (repo / 'tool.py').write_text(final, encoding='utf-8')
    return repo


def test_canary_reaches_a_script_that_ends_in_sys_exit(tmp_path):
    """Seen twice by reviewers: a canary placed at the end never ran for `sys.exit(main())` scripts."""
    repo = make_script_repo(tmp_path, SCRIPT_V1)
    done = mutate(repo, tmp_path, '--paths', 'tool.py', '--test-command', f'"{sys.executable}" -m pytest tests -q -x')
    assert done.returncode == 0, done.stderr
    assert 'import the project, not the copy' not in done.stderr
    assert int(summary(done.stdout)['mutants']) > 0


@pytest.mark.parametrize('head', [
    '"""Doc."""\nfrom __future__ import annotations\n',
    '"""Doc."""\nfrom __future__ import annotations\nfrom __future__ import division\n',
    '"""Doc\nover two lines."""\n',
    'from __future__ import annotations',
    '',
])
def test_canary_goes_after_the_docstring_and_future_imports(tmp_path, head):
    work = tmp_path / 'work'
    work.mkdir()
    (work / 'calc.py').write_bytes((head + '\nX: int = 1\n').encode())
    env = dict(os.environ, PYTHONPATH=str(work))
    red = om.canary_is_red(work, Path('calc.py'), [sys.executable, '-c', 'import calc'], env)  # not inside the assert: pytest would print the env dict argument
    assert red is True


def test_with_canary_puts_the_canary_right_after_docstring_and_future_import(tmp_path):
    source = om.with_canary(b'"""Doc."""\nfrom __future__ import annotations\nX = 1\n', tmp_path / 'm')
    lines = source.decode().splitlines()
    assert lines[:2] == ['"""Doc."""', 'from __future__ import annotations'] and 'os._exit' in lines[2]
    assert lines[3] == 'X = 1'


BOM = b'\xef\xbb\xbf'
HEADERS = {
    'bom_no_docstring': BOM + b'X = 1\n',
    'bom_comment': BOM + b'# header\nX = 1\n',
    'bom_docstring': BOM + b'"""Doc."""\nX = 1\n',
    'shebang_latin1': b'#!/usr/bin/env python\n# -*- coding: latin-1 -*-\nX = "\xe9"\n',
    'coding_line1_latin1': b'# coding=latin-1\n\nX = "\xe9"\n',
    'shebang_only': b'#!/usr/bin/env python\nX = 1\n',
}


@pytest.mark.parametrize('name', sorted(HEADERS))
def test_canary_keeps_the_bom_shebang_and_encoding_declaration_in_place(tmp_path, name):
    work = tmp_path / 'work'
    work.mkdir()
    original = HEADERS[name]
    (work / 'calc.py').write_bytes(original)
    env = dict(os.environ, PYTHONPATH=str(work))
    red = om.canary_is_red(work, Path('calc.py'), [sys.executable, '-c', 'import calc'], env)  # not inside the assert: pytest would print the env dict argument
    assert red is True
    assert (work / 'calc.py').read_bytes() == original  # restored byte-identical
    kept = om.with_canary(original, work / 'm')
    assert kept.startswith(original.split(b"X")[0]) and kept.count(BOM) == original.count(BOM)  # the header stays first


def test_canary_is_the_first_line_when_there_is_no_docstring_or_future_import(tmp_path):
    for body in (b'X = 1\n', b'import sys\n"""not a docstring"""\n', b'', b'1\n'):
        lines = om.with_canary(body, tmp_path / 'm').splitlines()
        assert 'os._exit' in lines[0].decode(), body


def test_canary_falls_back_to_the_end_when_the_source_does_not_parse(tmp_path):
    source = om.with_canary(b'def broken(:\n', tmp_path / 'm')
    assert source.startswith(b'def broken(:\n') and b'os._exit' in source.splitlines()[-1]


def test_import_path_puts_copy_sources_first_and_drops_project_entries(tmp_path):
    root, work = tmp_path / 'proj', tmp_path / 'work'
    (work / 'a' / 'src').mkdir(parents=True)
    (work / 'src').mkdir()
    root.mkdir()
    outside = tmp_path / 'elsewhere'
    outside.mkdir()
    entries = om.import_path(work, root, os.pathsep.join([str(root / 'sub'), str(outside)]))
    assert entries[-1] == str(outside) and str(root / 'sub') not in entries
    assert set(entries[:2]) == {str(work / 'src'), str(work / 'a' / 'src')} and entries[2] == str(work)


def accept_or_fail(root, base, label):
    om.tempfile.tempdir = base
    try:
        work, _ = om.create_work(root)
    except om.UsageError:
        return
    finally:
        om.tempfile.tempdir = None
    shutil_rmtree(work)
    pytest.fail(f'ALIAS TEMP ACCEPTED: {label}')


def shutil_rmtree(path):
    import shutil
    shutil.rmtree(path, ignore_errors=True)


def test_temp_given_as_an_alias_of_a_folder_in_the_project_is_refused(tmp_path):
    """Major (CWE-41): extended-length, UNC admin share, 8.3 short name and junction aliases of a folder inside
    the project must not let the copy be created inside the project."""
    repo = make_repo(tmp_path)
    inner = repo / 'tmpin'
    inner.mkdir()
    link = tmp_path / 'link_to_inner'
    make_junction(link, inner)
    accept_or_fail(repo, str(link), 'junction')
    if os.name == 'nt':
        accept_or_fail(repo, '\\\\?\\' + str(inner), 'extended-length')
        drive, rest = os.path.splitdrive(str(inner))
        accept_or_fail(repo, '\\\\localhost\\' + drive[0] + '$' + rest, 'UNC admin share')
        accept_or_fail(repo, str(inner).swapcase(), 'mixed case')
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.kernel32.GetShortPathNameW(str(inner), buf, 1024) and buf.value != str(inner):
            accept_or_fail(repo, buf.value, '8.3 short name')
    assert leftovers(inner) == []


def test_hard_link_read_only_evidence_keeps_its_attribute(tmp_path, monkeypatch):
    """Major: a test links a read-only file from outside into the copy; deleting the copy must not clear the
    read-only attribute of the original (hard links share it)."""
    monkeypatch.setattr(om.tempfile, 'tempdir', str(tmp_path / 'base'))
    (tmp_path / 'base').mkdir()
    root = tmp_path / 'proj'
    root.mkdir()
    evidence = tmp_path / 'evidence.txt'
    evidence.write_text('keep')
    os.chmod(evidence, 0o444)
    work, _ = om.create_work(root)
    try:
        os.link(evidence, work / 'ev.txt')
    except OSError:
        os.chmod(evidence, 0o644)
        pytest.skip('cannot create a hard link here')
    try:
        om.remove_work(work, root)
        assert not os.access(evidence, os.W_OK), 'EVIDENCE MADE WRITABLE'
        assert evidence.read_text() == 'keep'
    finally:
        os.chmod(evidence, 0o644)


def test_copy_tree_skips_everything_under_a_junction_or_symlink(tmp_path):
    """Test gap: untracked files below a link, at the top level and nested, are never copied."""
    root, dest, outside = tmp_path / 'proj', tmp_path / 'dest', tmp_path / 'outside'
    (outside / 'deep').mkdir(parents=True)
    (outside / 'deep' / 'x.txt').write_text('x')
    (root / 'a').mkdir(parents=True)
    (root / 'a' / 'real.txt').write_text('r')
    make_junction(root / 'link', outside)
    make_junction(root / 'a' / 'inner', outside)
    dest.mkdir()
    om.copy_tree(root, ['a/real.txt', 'link/deep/x.txt', 'a/inner/deep/x.txt'], dest)
    copied = sorted(p.relative_to(dest).as_posix() for p in dest.rglob('*') if p.is_file())
    assert copied == ['a/real.txt']


def test_test_files_for_follows_one_level_of_importers(tmp_path):
    (tmp_path / 'tests').mkdir()
    for name, text in {'calc.py': 'X = 1\n', 'api.py': 'import calc\n', 'other.py': 'Y = 2\n',
                       'tests/test_api.py': 'import api\n', 'tests/test_other.py': 'import other\n',
                       'tests/test_calc.py': 'import calc\n'}.items():
        (tmp_path / name).write_text(text)
    files = ['calc.py', 'api.py', 'other.py', 'tests/test_api.py', 'tests/test_other.py', 'tests/test_calc.py']
    assert om.test_files_for(tmp_path, files, 'calc') == ['tests/test_api.py', 'tests/test_calc.py']


def test_changed_file_with_glob_characters_is_read_literally(tmp_path):
    """`a[1].py` is a glob that also matches `a1.py`: the hunks of the sibling must not leak into it."""
    repo = make_repo(tmp_path)
    (repo / 'a1.py').write_text('1\n2\n3\n4\n5\n')
    (repo / 'a[1].py').write_text('x\n')
    commit_all(repo, 'add')
    (repo / 'a1.py').write_text('1\n2\n3\n4\nchanged\n')
    (repo / 'a[1].py').write_text('y\n')
    changed = om.changed_lines(repo, 'HEAD')
    assert changed['a[1].py'] == {1}, 'LITERAL PATHSPEC NOT USED'
    assert changed['a1.py'] == {5}


@pytest.mark.parametrize('base', ['HEAD~1..HEAD', 'HEAD..HEAD', '--end-of-options'])
def test_base_range_or_option_is_rejected(tmp_path, base):
    repo = make_repo(tmp_path)
    done = subprocess.run([sys.executable, '-I', str(TOOL), '--base=' + base], cwd=repo, capture_output=True,
                          text=True)
    assert done.returncode == 2 and 'not a commit' in done.stderr


def test_survivor_lines_carry_the_column(tmp_path):
    repo = make_repo(tmp_path, module='X = 1\n', test='from calc import f\n\n\ndef test_f():\n    assert f(1, 1, 1)\n')
    (repo / 'calc.py').write_text('def f(a, b, c):\n    return a or b or c\n')
    out = mutate(repo, tmp_path, '--per-line', '2').stdout
    survivors = [l for l in out.splitlines() if l.startswith('calc.py:2 boolean or -> and')]
    assert len(survivors) == 2 and len(set(survivors)) == 2 and all('(col ' in l for l in survivors)


def test_arid_check_looks_only_at_the_callee_chain():
    arid = 'def f(self, a):\n    log.info(a)\n    self.logger.warning(a)\n    print(a)\n'
    live = 'def f(a):\n    registry(log).save(a)\n    store(print).run(a)\n'
    assert om.mutants_for('m.py', arid.encode(), None, 5)[0] == []
    ops = [m.operator for m in om.mutants_for('m.py', live.encode(), None, 5)[0]]
    assert ops == ['remove-call', 'remove-call']


def test_workdir_option_and_setting_hold_the_copy_outside_the_project(tmp_path):
    repo = make_repo(tmp_path, test=WEAK_TEST)
    (repo / 'calc.py').write_text(MODULE_V1.replace('value < low', 'value <= low'))
    work = tmp_path / 'wd'
    work.mkdir()
    done = mutate(repo, tmp_path, '--workdir', str(work))
    assert done.returncode == 0 and leftovers(work) == []
    (repo / '.claude').mkdir()
    (repo / '.claude' / 'orion.json').write_text(json.dumps({'mutate_workdir': str(repo / 'tmpin')}))
    (repo / 'tmpin').mkdir()
    done = mutate(repo, tmp_path)
    assert done.returncode == 2 and 'overlaps the project' in done.stderr
    assert leftovers(repo / 'tmpin') == []
    assert mutate(repo, tmp_path, '--workdir', str(tmp_path / 'missing')).returncode == 2


# ------------------------------------------------------------------------------------------------ round 2: the class
# "the tests import or write the project instead of the copy"

def editable_python(tmp_path, project_path, hostile=False):
    """A fresh venv that sees the project like an editable install: a .pth line puts `project_path` on sys.path
    (hostile: inserted at the FRONT, so it even beats PYTHONPATH). Returns its python."""
    import venv
    home = tmp_path / 'editable_venv'
    venv.create(home, with_pip=False)
    site = home / 'Lib' / 'site-packages' if os.name == 'nt' else next((home / 'lib').glob('python*')) / 'site-packages'
    import pytest as pytest_module
    (site / 'zz_pytest.pth').write_text(str(Path(pytest_module.__file__).parents[1]) + '\n')
    if hostile:
        (site / 'zz_editable.pth').write_text(f'import sys; sys.path.insert(0, {str(project_path)!r})\n')
    else:
        (site / 'zz_editable.pth').write_text(str(project_path) + '\n')
    return home / ('Scripts' if os.name == 'nt' else 'bin') / ('python.exe' if os.name == 'nt' else 'python')


def run_tool(repo, tmp_path, python, *args):
    temp = tmp_path / 'tmpdir'
    temp.mkdir(exist_ok=True)
    env = dict(os.environ, TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp))
    env.pop('PYTHONPATH', None)
    return subprocess.run([str(python), '-I', str(TOOL), '--base', 'HEAD', *args], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=300)


def make_lib_repo(tmp_path, with_init=True, extra_tests=None):
    """Package under sub/lib/pkg (not a `src` folder); the test writes a cache next to the module it imports."""
    repo = tmp_path / 'proj'
    pkg = repo / 'sub' / 'lib' / 'pkg'
    pkg.mkdir(parents=True)
    (repo / 'sub' / 'tests').mkdir()
    if with_init:
        (pkg / '__init__.py').write_text('')
    (pkg / 'calc.py').write_text('def clamp(v, lo):\n    return 0\n')
    (repo / 'sub' / 'tests' / 'test_calc.py').write_text(
        'import pathlib\nfrom pkg import calc\n\n\ndef test_clamp():\n'
        '    (pathlib.Path(calc.__file__).parent / "cache.txt").write_text("x")\n'
        '    assert calc.clamp(1, 5) == 5\n    assert calc.clamp(7, 5) == 7\n')
    for name, text in (extra_tests or {}).items():
        (repo / 'sub' / 'tests' / name).write_text(text)
    (repo / '.gitignore').write_text('cache.txt\n')
    run_git(repo, 'init', '-q')
    commit_all(repo)
    (pkg / 'calc.py').write_text('def clamp(v, lo):\n    if v < lo:\n        return lo\n    return v\n')
    return repo, pkg


LOAD_BY_PATH = ('import importlib.util, pathlib\n\n\ndef test_loads_the_copy_by_file_path():\n'
                '    path = pathlib.Path(__file__).parent.parent / "lib" / "pkg" / "calc.py"\n'
                '    spec = importlib.util.spec_from_file_location("by_path", path)\n'
                '    spec.loader.exec_module(importlib.util.module_from_spec(spec))\n')


def test_editable_non_src_layout_with_a_test_that_loads_the_copy_by_path(tmp_path):
    """Round 2 blocker: the canary alone is fooled by one test that loads the copy by file path."""
    repo, pkg = make_lib_repo(tmp_path, extra_tests={'test_by_path.py': LOAD_BY_PATH})
    python = editable_python(tmp_path, repo / 'sub' / 'lib')
    before = tree_hash(repo)
    done = run_tool(repo, tmp_path, python)
    assert not (pkg / 'cache.txt').exists(), 'PROJECT WRITTEN BY THE TESTS'
    assert tree_hash(repo) == before, 'PROJECT CHANGED'
    assert done.returncode == 0, done.stderr
    survivors = [l for l in done.stdout.splitlines() if l.startswith('sub/lib/pkg/calc.py')]
    assert len(survivors) == 1 and 'comparison < -> <=' in survivors[0], 'FALSE SURVIVORS FROM THE PROJECT IMPORT'


def test_hostile_import_hook_is_refused_before_any_test_runs(tmp_path):
    """Round 2: a hook that puts the project in front of everything. Detection must come BEFORE the tests run."""
    repo, pkg = make_lib_repo(tmp_path)
    python = editable_python(tmp_path, repo / 'sub' / 'lib', hostile=True)
    before = tree_hash(repo)
    done = run_tool(repo, tmp_path, python)
    assert not (pkg / 'cache.txt').exists(), 'PROJECT WRITTEN BEFORE ANY CHECK'
    assert done.returncode == 2 and 'nothing was run' in done.stderr and 'outside the copy' in done.stderr
    assert tree_hash(repo) == before and 'mutants=' not in done.stdout


def test_tripwire_names_the_files_when_the_tests_wrote_into_the_project(tmp_path):
    """Residual class member (a namespace package no check can resolve): loud, naming the ignored file."""
    repo, pkg = make_lib_repo(tmp_path, with_init=False)
    python = editable_python(tmp_path, repo / 'sub' / 'lib')
    done = run_tool(repo, tmp_path, python)
    assert done.returncode == 2 and 'cache.txt' in done.stderr and 'project changed during' in done.stderr, \
        'TRIPWIRE SILENT'


def test_canary_needs_its_own_marker_not_any_failure(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    (work / 'calc.py').write_text('X = 1\n')
    env = dict(os.environ, PYTHONPATH=str(work))
    ok = om.canary_is_red(work, Path('calc.py'), [sys.executable, '-c', 'import calc'], env)
    assert ok is True and (work / 'calc.py').read_text() == 'X = 1\n' and not (work / om.CANARY_MARKER).exists()
    red = om.canary_is_red(work, Path('calc.py'), [sys.executable, '-c', 'raise SystemExit(1)'], env)  # not inside the assert: pytest would print the env dict argument
    assert red is False
    red = om.canary_is_red(work, Path('calc.py'), [sys.executable, '-c', 'raise SystemExit(99)'], env)  # not inside the assert: pytest would print the env dict argument
    assert red is False
    red = om.canary_is_red(work, Path('calc.py'), [sys.executable, '-c', 'pass'], env)  # not inside the assert: pytest would print the env dict argument
    assert red is False
    red = om.canary_is_red(work, Path('calc.py'), [sys.executable, '-I', '-c', 'import calc'], env)  # not inside the assert: pytest would print the env dict argument
    assert red is False
    done = subprocess.run([sys.executable, '-c', 'import calc'], env=env, cwd=work, capture_output=True)
    assert done.returncode == 0  # the restored file imports cleanly: the canary leaves nothing behind


def test_canary_code_exits_with_the_documented_code(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    (work / 'calc.py').write_text('X = 1\n')
    seen = {}

    def spy(command, cwd, env, timeout, capture):
        seen['code'] = subprocess.run(command, cwd=cwd, env=env).returncode
        return seen['code'], ''

    orig = om.run_command
    om.run_command = spy
    try:
        om.canary_is_red(work, Path('calc.py'), [sys.executable, '-c', 'import calc'],
                         dict(os.environ, PYTHONPATH=str(work)))
    finally:
        om.run_command = orig
    assert seen['code'] == om.CANARY_EXIT == 99


@pytest.mark.parametrize('rel, roots, names', [
    ('sub/lib/pkg/calc.py', ['sub/lib'], ['pkg.calc']),
    ('sub/lib/pkg/__init__.py', ['sub/lib'], ['pkg']),
    ('calc.py', [''], ['calc']),
    ('sub/src/ns/calc.py', ['sub/src/ns', 'sub/src'], ['calc', 'ns.calc']),
])
def test_module_layout_finds_package_roots_and_names(tmp_path, rel, roots, names):
    work = tmp_path / 'work'
    path = work / rel
    path.parent.mkdir(parents=True)
    path.write_text('')
    if rel.startswith('sub/lib'):
        (work / 'sub' / 'lib' / 'pkg' / '__init__.py').write_text('')
    got_roots, got_names = om.module_layout(work, rel)
    assert got_names == names
    assert [os.path.normcase(r) for r in got_roots] == [os.path.normcase(str(work / r) if r else str(work))
                                                        for r in roots]


def test_import_path_order_filters_and_scan_rules(tmp_path):
    root, work = tmp_path / 'proj', tmp_path / 'work'
    root.mkdir()
    for rel in ('a/src', 'a/b/c/d/e/f/g/src', '.git/src', '__pycache__/src', 'real/src'):
        (work / rel).mkdir(parents=True)
    outside = tmp_path / 'elsewhere'
    (outside / 'src').mkdir(parents=True)
    make_junction(work / 'linked', outside)
    inherited = os.pathsep.join([str(root / 'lib'), str(outside), str(outside)])
    entries = om.import_path(work, root, inherited, [str(work / 'first')])
    assert entries[0] == str(work / 'first')
    sources = {str(work / 'a' / 'src'), str(work / 'real' / 'src')}
    assert set(entries[1:3]) == sources and entries[3] == str(work) and entries[4:] == [str(outside)]
    assert len(entries) == 5  # .git, __pycache__, links and too-deep folders are not scanned; duplicates dropped


def test_project_state_and_tripwire(tmp_path, capsys):
    root = tmp_path / 'proj'
    (root / 'd').mkdir(parents=True)
    (root / '.git').mkdir()
    (root / '.git' / 'HEAD').write_text('x')
    (root / 'd' / 'a.txt').write_text('1')
    (root / 'b.txt').write_text('1')
    watched = om.project_state(root)
    assert sorted(watched) == ['b.txt', 'd/a.txt']
    assert om.tripped(root, watched, 'x') is False
    (root / 'd' / 'a.txt').write_text('22')
    (root / 'ignored.cache').write_text('z')
    (root / 'b.txt').unlink()
    assert om.tripped(root, watched, 'the test run') is True
    err = capsys.readouterr().err
    assert 'during the test run' in err and 'd/a.txt' in err and 'ignored.cache' in err and 'b.txt' in err


def test_tripwire_summarizes_long_lists(tmp_path, capsys):
    root = tmp_path / 'proj'
    root.mkdir()
    watched = om.project_state(root)
    for i in range(13):
        (root / f'f{i:02}.txt').write_text('x')
    assert om.tripped(root, watched, 'run') is True
    assert 'and 3 more' in capsys.readouterr().err


def test_survivor_label_is_exact_and_has_the_column():
    found, note = om.mutants_for('m.py', b'def f(a):\n    return a < 1\n', None, 1)
    assert note is None and len(found) == 1
    assert found[0].label() == 'm.py:2 comparison < -> <= (col 14)'
    assert found[0].column == 14


def test_same_file_and_inside_fail_closed_on_a_failed_stat(tmp_path):
    (tmp_path / 'a').mkdir()
    (tmp_path / 'b').mkdir()
    missing = tmp_path / 'missing'
    assert om.same_file(tmp_path / 'a', tmp_path / 'a', False) is True
    assert om.same_file(tmp_path / 'a', tmp_path / 'b', False) is False
    assert om.same_file(tmp_path / 'a', missing, True) is True and om.same_file(tmp_path / 'a', missing, False) is False
    assert om.inside(missing / 'x', tmp_path / 'b') is True  # cannot be examined: counts as inside, caller refuses
    assert om.inside(missing / 'x', tmp_path / 'b', on_error=False) is False
    assert om.inside(tmp_path / 'a', tmp_path / 'b') is False and om.inside(tmp_path / 'a', tmp_path) is True


def test_work_base_refuses_unc_and_extended_paths_and_links(tmp_path):
    with pytest.raises(om.UsageError, match='UNC or extended-length'):
        om.work_base('\\\\host\\share')
    with pytest.raises(om.UsageError, match='UNC or extended-length'):
        om.work_base('\\\\?\\' + str(tmp_path))
    with pytest.raises(om.UsageError, match='existing real folder'):
        om.work_base(str(tmp_path / 'missing'))
    assert om.work_base(str(tmp_path)) == str(tmp_path)


def test_create_work_returns_the_validated_base_and_remove_work_checks_against_it(tmp_path, capsys):
    root = tmp_path / 'proj'
    base = tmp_path / 'base'
    other = tmp_path / 'other'
    for folder in (root, base, other):
        folder.mkdir()
    work, validated = om.create_work(root, str(base))
    assert same_dir(validated, base) and same_dir(work.parent, base)
    assert om.remove_work(work, root, str(other)) is False  # the parent is not the base it is checked against
    assert 'not deleting' in capsys.readouterr().err and work.exists()
    assert om.remove_work(work, root, validated) is True and not work.exists()


def same_dir(a, b):
    return os.path.samefile(a, b)


def test_skip_dirs_are_neither_copied_nor_scanned(tmp_path):
    root, dest = tmp_path / 'proj', tmp_path / 'dest'
    for rel in ('__pycache__/x.pyc', '.pytest_cache/y.txt', 'keep/z.txt'):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text('x')
    dest.mkdir()
    om.copy_tree(root, ['__pycache__/x.pyc', '.pytest_cache/y.txt', 'keep/z.txt'], dest)
    assert sorted(p.relative_to(dest).as_posix() for p in dest.rglob('*') if p.is_file()) == ['keep/z.txt']


# ------------------------------------------------------------------------------------------------ round 3 minors

def run_main_in(repo, monkeypatch, tmp_path):
    temp = tmp_path / 'tmpdir'
    temp.mkdir(exist_ok=True)
    monkeypatch.setattr(om.tempfile, 'tempdir', str(temp))
    monkeypatch.chdir(repo)
    return om.main(['--base', 'HEAD'])


def test_probe_that_prints_non_json_stops_with_exit_2(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path, test=WEAK_TEST)
    (repo / 'calc.py').write_text(MODULE_V1.replace('value < low', 'value <= low'))
    real_run = subprocess.run

    def fake_run(command, *args, **kwargs):
        if len(command) > 2 and command[1] == '-c' and command[2] == om.PROBE:
            return subprocess.CompletedProcess(command, 0, stdout='not json', stderr='boom')
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(om.subprocess, 'run', fake_run)
    assert run_main_in(repo, monkeypatch, tmp_path) == 2
    err = capsys.readouterr().err
    assert 'could not check where modules resolve' in err and 'nothing was run' in err


def test_finder_that_raises_keeps_its_error_line_and_stops_with_exit_2(tmp_path, monkeypatch, capsys):
    hook = tmp_path / 'hook'
    hook.mkdir()
    (hook / 'sitecustomize.py').write_text(
        'import sys\n\n\nclass Boom:\n    def find_spec(self, name, path=None, target=None):\n'
        '        if name == "boomer":\n            raise RuntimeError("finder exploded")\n        return None\n\n\n'
        'sys.meta_path.insert(0, Boom())\n')
    repo = make_repo(tmp_path, module='X = 1\n', test='import boomer\n\n\ndef test_x():\n    assert True\n')
    (repo / 'boomer.py').write_text('Y = 2 < 3\n')
    monkeypatch.setenv('PYTHONPATH', str(hook))
    assert run_main_in(repo, monkeypatch, tmp_path) == 2
    err = capsys.readouterr().err
    assert 'boomer: error:' in err and 'finder exploded' in err and 'nothing was run' in err


def leaking_repo(tmp_path, at_import):
    leak = 'open(os.environ["PROJECT_DIR"] + "/leak.txt", "w").write("x")\n'
    body = ('import os\n' + leak + 'from calc import clamp\n\n\ndef test_clamp():\n    assert clamp(1, 5, 9) == 5\n'
            if at_import else
            'import os\nfrom calc import clamp\n\n\ndef test_clamp():\n    ' + leak.replace('\n', '') +
            '\n    assert clamp(1, 5, 9) == 5\n')
    repo = make_repo(tmp_path, test=body)
    (repo / 'calc.py').write_text(MODULE_V1 + '\n\nZ = 1\n')
    return repo


@pytest.mark.parametrize('at_import, stage', [(True, 'the canary run'), (False, 'the baseline run')])
def test_tripwire_stop_exits_with_exactly_2(tmp_path, at_import, stage):
    repo = leaking_repo(tmp_path, at_import)
    done = mutate(repo, tmp_path, env_extra={'PROJECT_DIR': str(repo)})
    assert done.returncode == 2, done.stderr
    assert f'during {stage}' in done.stderr and 'leak.txt' in done.stderr and 'mutants=' not in done.stdout


@pytest.mark.parametrize('count, more', [(10, False), (11, True)])
def test_tripwire_lists_up_to_ten_files_before_saying_more(tmp_path, capsys, count, more):
    root = tmp_path / 'proj'
    root.mkdir()
    watched = om.project_state(root)
    for i in range(count):
        (root / f'f{i:02}.txt').write_text('x')
    assert om.tripped(root, watched, 'run') is True
    err = capsys.readouterr().err
    assert ('and 1 more' in err) is more and ('f09.txt' in err) and (('f10.txt' in err) is False)


def test_module_layout_ignores_an_init_file_at_the_copy_root(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    (work / '__init__.py').write_text('')
    assert om.module_layout(work, '__init__.py')[1] == []


# ------------------------------------------------------------------------------------------------ parallel jobs and cap
# Threat table of the parallel run (each row has a test below):
#   one copy per job, never shared ........ test_every_job_has_its_own_copy_and_jobs_never_exceed_the_mutants
#   a crash or Ctrl-C in one job .......... test_a_crash_in_one_job_stops_the_others_and_removes_every_copy
#   a timeout leaves a child running ...... test_timeout_kills_the_whole_process_tree
#   the project written to by a job ....... test_project_is_byte_identical_and_no_copy_is_left_with_jobs
#   completion order leaks into results ... test_parallel_results_equal_sequential_and_order_is_deterministic
#   one function eats the whole budget .... test_cap_* (priority, files, lines)
#   a bad number reaches the pool ......... test_jobs_and_cap_are_validated

def many_functions(count):
    return ''.join(f'def f{i}(x):\n    return x < {i + 2}\n\n\n' for i in range(count))


def many_tests(count):
    body = ''.join(f'    assert f{i}(0)\n' + (f'    assert not f{i}({i + 2})\n' if i % 2 else '') for i in range(count))
    return (f'from calc import {", ".join(f"f{i}" for i in range(count))}\n\n\ndef test_all():\n{body}')


def make_many_repo(tmp_path, count):
    repo = make_repo(tmp_path, module='X = 1\n', test=many_tests(count))
    (repo / 'calc.py').write_text(many_functions(count))
    return repo


def run_inproc(repo, monkeypatch, tmp_path, *args):
    """Run main in this process with every create_work call recorded; return (exit code, the copies created)."""
    temp = tmp_path / 'tmpdir'
    temp.mkdir(exist_ok=True)
    monkeypatch.setattr(om.tempfile, 'tempdir', str(temp))
    monkeypatch.chdir(repo)
    created = []
    real = om.create_work

    def recording(*a, **k):
        result = real(*a, **k)
        created.append(result[0])
        return result

    monkeypatch.setattr(om, 'create_work', recording)
    return om.main(['--base', 'HEAD', *args]), created


def test_parallel_results_equal_sequential_and_order_is_deterministic(tmp_path):
    repo = make_many_repo(tmp_path, 10)
    runs = {}
    for label, jobs in (('one', '1'), ('four', '4'), ('four-again', '4')):
        detail = tmp_path / f'{label}.json'
        done = mutate(repo, tmp_path, '--jobs', jobs, '--max-mutants', '999', '--json', str(detail))
        assert done.returncode == 0, done.stderr
        runs[label] = (json.loads(detail.read_text())['details'],
                       [l for l in done.stdout.splitlines() if not l.startswith('mutants=')])
    assert len(runs['one'][0]) == 20
    statuses = {m['status'] for m in runs['one'][0]}
    assert statuses == {'killed', 'survived'}  # the fixture is a real mix, so equality means something
    assert runs['one'] == runs['four'] == runs['four-again']
    keys = [(m['file'], m['line'], m['column']) for m in runs['four'][0]]
    assert keys == sorted(keys)


def test_every_job_has_its_own_copy_and_jobs_never_exceed_the_mutants(tmp_path, monkeypatch):
    repo = make_many_repo(tmp_path, 3)  # 6 mutants
    code, created = run_inproc(repo, monkeypatch, tmp_path, '--jobs', '3')
    assert code == 0 and len(created) == 3 and len(set(created)) == 3
    assert leftovers(tmp_path / 'tmpdir') == []
    code, created = run_inproc(repo, monkeypatch, tmp_path, '--jobs', '40')
    assert len(created) == 6  # never more copies than mutants
    code, created = run_inproc(repo, monkeypatch, tmp_path, '--jobs', '1')
    assert len(created) == 1


def test_default_jobs_is_half_the_cpus_and_setting_overrides_it(tmp_path, monkeypatch):
    repo = make_many_repo(tmp_path, 4)  # 8 mutants
    monkeypatch.setattr(om.os, 'cpu_count', lambda: 4)
    assert len(run_inproc(repo, monkeypatch, tmp_path)[1]) == 2
    monkeypatch.setattr(om.os, 'cpu_count', lambda: 3)
    assert len(run_inproc(repo, monkeypatch, tmp_path)[1]) == 1
    monkeypatch.setattr(om.os, 'cpu_count', lambda: 1)
    assert len(run_inproc(repo, monkeypatch, tmp_path)[1]) == 1  # at least one job
    monkeypatch.setattr(om.os, 'cpu_count', lambda: None)
    assert len(run_inproc(repo, monkeypatch, tmp_path)[1]) == 1
    (repo / '.claude').mkdir()
    (repo / '.claude' / 'orion.json').write_text('{"mutate_jobs": 4}')
    monkeypatch.setattr(om.os, 'cpu_count', lambda: 1)
    assert len(run_inproc(repo, monkeypatch, tmp_path)[1]) == 4
    assert len(run_inproc(repo, monkeypatch, tmp_path, '--jobs', '2')[1]) == 2  # the flag wins


@pytest.mark.parametrize('crash', [RuntimeError('job exploded'), KeyboardInterrupt()])
def test_a_crash_in_one_job_stops_the_others_and_removes_every_copy(tmp_path, monkeypatch, crash):
    repo = make_many_repo(tmp_path, 6)
    real_run, calls = om.run_command, []

    def flaky(*args, **kwargs):
        if kwargs.get('stop') is None:
            return real_run(*args, **kwargs)  # the canary and the baseline run normally
        calls.append(1)
        if len(calls) == 3:
            raise crash
        return real_run(*args, **kwargs)

    monkeypatch.setattr(om, 'run_command', flaky)
    temp = tmp_path / 'tmpdir'
    temp.mkdir()
    monkeypatch.setattr(om.tempfile, 'tempdir', str(temp))
    monkeypatch.chdir(repo)
    before = tree_hash(repo)
    with pytest.raises(type(crash)):
        om.main(['--base', 'HEAD', '--jobs', '3', '--max-mutants', '999'])
    assert leftovers(temp) == []
    assert tree_hash(repo) == before
    assert len(calls) < 12  # the other jobs stopped instead of finishing the queue


def test_project_is_byte_identical_and_no_copy_is_left_with_jobs(tmp_path):
    repo = make_many_repo(tmp_path, 6)
    before = tree_hash(repo)
    status = subprocess.run(['git', 'status', '--porcelain'], cwd=repo, capture_output=True, text=True).stdout
    temp = tmp_path / 'tmpdir'
    done = mutate(repo, tmp_path, '--jobs', '4', temp=temp)
    assert done.returncode == 0, done.stderr
    assert tree_hash(repo) == before
    assert subprocess.run(['git', 'status', '--porcelain'], cwd=repo, capture_output=True,
                          text=True).stdout == status
    assert leftovers(temp) == []


def test_timeout_kills_the_whole_process_tree(tmp_path):
    """A hung test run spawns a child that keeps writing a heartbeat; after the timeout the heartbeat must stop."""
    repo = make_repo(tmp_path, module='X = 1\n')
    (repo / 'check_it.py').write_text(
        'import subprocess, sys, time\nimport calc\n\nif calc.v() == 1:\n    sys.exit(0)\n'
        'child = "import sys, time\\nwhile True:\\n    open(sys.argv[1], \'a\').write(\'x\')\\n    time.sleep(0.1)"\n'
        'subprocess.Popen([sys.executable, "-c", child, sys.argv[1]])\ntime.sleep(600)\n')
    run_git(repo, 'add', '-A')
    run_git(repo, 'commit', '-q', '-m', 'checker')
    (repo / 'calc.py').write_text('def v():\n    return 1\n')
    heartbeat = tmp_path / 'heartbeat.txt'
    command = f'"{sys.executable}" check_it.py "{heartbeat}"'
    done = mutate(repo, tmp_path, '--test-command', command, '--jobs', '2', '--min-timeout', '2',
                  '--timeout-factor', '1')
    assert done.returncode == 0, done.stderr
    assert summary(done.stdout)['timeout'] == '2'
    first = heartbeat.stat().st_size
    assert first > 0  # the child really started
    time.sleep(1.0)
    size = heartbeat.stat().st_size
    time.sleep(0.8)
    assert heartbeat.stat().st_size == size  # nothing is still writing: no orphan
    assert leftovers(tmp_path / 'tmpdir') == []


def fake(rel, line, operator, column=1):
    return om.Mutant(rel, line, operator, 0, 0, b'', b'', column)


def test_spread_order_covers_every_index_and_spreads_prefixes():
    for count in (0, 1, 2, 3, 7, 8, 33):
        assert sorted(om.spread_order(count)) == list(range(count))
    assert om.spread_order(8)[:2] == [0, 4]
    assert om.spread_order(8)[:4] == [0, 4, 2, 6]


def test_cap_is_not_applied_below_the_limit_and_output_is_sorted():
    mutants = [fake('b.py', 3, 'comparison'), fake('a.py', 9, 'boolean'), fake('a.py', 2, 'comparison', 7)]
    chosen, skipped = om.cap_mutants(mutants, 3)
    assert skipped == 0 and [(m.rel, m.line) for m in chosen] == [('a.py', 2), ('a.py', 9), ('b.py', 3)]


def test_cap_takes_operator_priority_first():
    mutants = [fake('a.py', i, 'remove-call') for i in range(1, 6)] + [fake('a.py', 10 + i, 'comparison') for i in range(2)]
    chosen, skipped = om.cap_mutants(mutants, 3)
    assert skipped == 4
    assert sorted(m.operator for m in chosen) == ['comparison', 'comparison', 'remove-call']


def test_cap_spreads_over_files_and_over_lines():
    big = [fake('big.py', line, 'comparison') for line in range(1, 41)]
    small = [fake('small.py', 1, 'comparison'), fake('small.py', 2, 'comparison')]
    chosen, skipped = om.cap_mutants(big + small, 6)
    files = [m.rel for m in chosen]
    assert skipped == 36 and files.count('small.py') == 2 and files.count('big.py') == 4  # no file takes it all
    lines = sorted(m.line for m in chosen if m.rel == 'big.py')
    assert lines[0] == 1 and lines[-1] >= 21 and len(set(lines)) == 4  # spread, not the first four lines
    twice = [fake('a.py', 1, 'comparison', 1), fake('a.py', 1, 'comparison', 9), fake('a.py', 7, 'comparison'),
             fake('a.py', 9, 'comparison')]
    chosen, _ = om.cap_mutants(twice, 3)
    assert {m.line for m in chosen} == {1, 7, 9}  # every line has one before any line has two


def test_cap_message_counts_the_skipped_candidates_and_says_how_to_run_them(tmp_path):
    repo = make_many_repo(tmp_path, 10)  # 20 candidates
    detail = tmp_path / 'r.json'
    done = mutate(repo, tmp_path, '--max-mutants', '5', '--jobs', '2', '--json', str(detail))
    assert done.returncode == 0, done.stderr
    assert summary(done.stdout)['mutants'] == '5'
    assert 'capped at 5 mutants, 15 candidates skipped by the cap; --max-mutants 20 runs them all (in a review, only when the orchestrator asks).' in done.stdout
    assert json.loads(detail.read_text())['skipped_by_cap'] == 15
    quiet = mutate(repo, tmp_path, '--max-mutants', '20', '--jobs', '2')
    assert summary(quiet.stdout)['mutants'] == '20' and 'skipped by the cap' not in quiet.stdout


def test_default_cap_is_30_and_the_setting_changes_it(tmp_path):
    assert om.DEFAULT_MAX_MUTANTS == 30
    repo = make_many_repo(tmp_path, 17)  # 34 candidates
    done = mutate(repo, tmp_path, '--jobs', '4')
    assert summary(done.stdout)['mutants'] == '30' and '4 candidates skipped by the cap' in done.stdout
    (repo / '.claude').mkdir()
    (repo / '.claude' / 'orion.json').write_text('{"mutate_max": 6}')
    done = mutate(repo, tmp_path, '--jobs', '4')
    assert summary(done.stdout)['mutants'] == '6' and '28 candidates skipped by the cap' in done.stdout


@pytest.mark.parametrize('args', [['--jobs', '0'], ['--jobs', '-2'], ['--jobs', '65'], ['--jobs', 'many'],
                                  ['--max-mutants', '0'], ['--max-mutants', '-1'], ['--max-mutants', 'x']])
def test_jobs_and_cap_are_validated(tmp_path, args):
    repo = make_repo(tmp_path)
    (repo / 'calc.py').write_text(MODULE_V1.replace('value < low', 'value <= low'))
    done = mutate(repo, tmp_path, *args)
    assert done.returncode == 2 and 'mutants=' not in done.stdout
    assert leftovers(tmp_path / 'tmpdir') == []


@pytest.mark.parametrize('settings', ['{"mutate_jobs": "4"}', '{"mutate_jobs": true}', '{"mutate_jobs": 0}',
                                      '{"mutate_max": 0}', '{"mutate_max": "9"}', '{"mutate_max": false}'])
def test_bad_settings_for_jobs_and_cap_are_refused(tmp_path, settings):
    repo = make_repo(tmp_path)
    (repo / 'calc.py').write_text(MODULE_V1.replace('value < low', 'value <= low'))
    (repo / '.claude').mkdir()
    (repo / '.claude' / 'orion.json').write_text(settings)
    done = mutate(repo, tmp_path)
    assert done.returncode == 2 and 'must be an integer' in done.stderr


# ------------------------------------------------------------------------------------------------ correction round 1
# Findings of the independent review, one regression test each:
#   timeouts under parallel load ........ test_parallel_load_does_not_turn_survivors_into_timeouts,
#                                         test_timed_out_mutants_are_rerun_alone_and_only_that_run_counts
#   orphaned grandchild on Windows ...... test_timeout_with_orphaned_grandchild
#   runs really overlap, bounds ......... test_jobs_run_at_the_same_time, test_smallest_cap_and_largest_jobs_are_accepted
#   cap starves an operator ............. test_cap_keeps_a_place_for_every_operator
#   copies made from the live project ... test_extra_copies_come_from_the_first_copy_not_the_live_project
#   docs ................................ test_help_says_when_to_use_one_job

BURN = 'import time\nt = time.process_time()\nwhile time.process_time() - t < 1.0:\n    pass\n'
BURN_CHECK = ('import subprocess, sys\nimport calc\n'
              f'procs = [subprocess.Popen([sys.executable, "burn.py"]) for _ in range({os.cpu_count() or 4})]\n'
              'sys.exit(max(p.wait() for p in procs))\n')


def test_parallel_load_does_not_turn_survivors_into_timeouts(tmp_path):
    """The suite of the project is CPU heavy: with several jobs every run is slower than the unloaded baseline that
    set the timeout. Survivors must stay survivors."""
    repo = make_repo(tmp_path, module='X = 1\n')
    (repo / 'check.py').write_text(BURN_CHECK)
    (repo / 'burn.py').write_text(BURN)
    run_git(repo, 'add', '-A')
    run_git(repo, 'commit', '-q', '-m', 'checker')
    (repo / 'calc.py').write_text(many_functions(3))
    results = {}
    for jobs in ('1', '4'):
        detail = tmp_path / f'j{jobs}.json'
        done = mutate(repo, tmp_path, '--test-command', f'"{sys.executable}" check.py', '--jobs', jobs,
                      '--max-mutants', '999', '--min-timeout', '1', '--timeout-factor', '2', '--json', str(detail))
        assert done.returncode == 0, done.stderr
        results[jobs] = json.loads(detail.read_text())
    one, many = results['1'], results['4']
    assert one['survived'] == 6 and one['timeout'] == 0 and one.get('rechecked', 0) == 0
    assert many['survived'] == one['survived'] and many['timeout'] == 0, \
        f"SURVIVORS BECAME TIMEOUTS UNDER LOAD: {many['timeout']}"
    assert many.get('rechecked', 0) > 0  # the load was real: the re-run alone is what saved them


def test_timed_out_mutants_are_rerun_alone_and_only_that_run_counts(tmp_path, monkeypatch, capsys):
    repo = make_many_repo(tmp_path, 3)  # 6 mutants
    real_run, calls = om.run_command, []

    def slow_then_normal(*args, **kwargs):
        if kwargs.get('stop') is None:
            return real_run(*args, **kwargs)
        calls.append(1)
        if len(calls) <= 6:  # the whole parallel phase "times out"
            return None, ''
        return real_run(*args, **kwargs)  # the re-runs alone behave normally

    monkeypatch.setattr(om, 'run_command', slow_then_normal)
    detail = tmp_path / 'r.json'
    code, _ = run_inproc(repo, monkeypatch, tmp_path, '--jobs', '2', '--max-mutants', '999', '--json', str(detail))
    assert code == 0 and len(calls) == 12
    data = json.loads(detail.read_text())
    assert data['timeout'] == 0 and data['rechecked'] == 6 and data['killed'] + data['survived'] == 6
    assert {m['status'] for m in data['details']} <= {'killed', 'survived'}
    assert '6 mutants timed out under load' in capsys.readouterr().out


def test_a_real_hang_still_counts_as_a_timeout_after_the_rerun(tmp_path):
    repo = make_repo(tmp_path, module='X = 1\n')
    (repo / 'check_it.py').write_text('import sys, time\nimport calc\n\nif calc.v() == 1:\n    sys.exit(0)\n'
                                      'time.sleep(600)\n')
    run_git(repo, 'add', '-A')
    run_git(repo, 'commit', '-q', '-m', 'checker')
    (repo / 'calc.py').write_text('def v():\n    return 1\n')
    done = mutate(repo, tmp_path, '--test-command', f'"{sys.executable}" check_it.py', '--jobs', '2',
                  '--min-timeout', '1', '--timeout-factor', '1')
    assert done.returncode == 0, done.stderr
    assert summary(done.stdout)['timeout'] == '2' and summary(done.stdout)['survived'] == '0'
    assert '2 mutants timed out under load' in done.stdout


MIDDLE = ('import subprocess, sys, time\nimport calc\nif calc.v() == 1:\n    sys.exit(0)\n'
          '# the middle process starts the grandchild and exits at once: the grandchild loses its parent link\n'
          "subprocess.Popen([sys.executable, 'mid.py', sys.argv[1]]).wait()\ntime.sleep(600)\n")
MID = "import subprocess, sys\nsubprocess.Popen([sys.executable, 'child.py', sys.argv[1]])\n"
CHILD = ("import os, sys, time\nopen(sys.argv[1] + '.pid', 'a').write(str(os.getpid()) + ' ')\nwhile True:\n"
         "    open(sys.argv[1], 'a').write('x')\n    time.sleep(0.1)\n")


def test_timeout_with_orphaned_grandchild(tmp_path):
    """A grandchild whose parent already exited cannot be found by walking parent links (taskkill /T); the Job
    Object on Windows holds it anyway."""
    repo = make_repo(tmp_path, module='X = 1\n')
    (repo / 'check_it.py').write_text(MIDDLE)
    (repo / 'mid.py').write_text(MID)
    (repo / 'child.py').write_text(CHILD)
    run_git(repo, 'add', '-A')
    run_git(repo, 'commit', '-q', '-m', 'checker')
    (repo / 'calc.py').write_text('def v():\n    return 1\n')
    heartbeat = tmp_path / 'hb.txt'
    pidfile = Path(str(heartbeat) + '.pid')
    done = mutate(repo, tmp_path, '--test-command', f'"{sys.executable}" check_it.py "{heartbeat}"', '--jobs', '2',
                  '--min-timeout', '2', '--timeout-factor', '1')
    try:
        assert done.returncode == 0, done.stderr
        size = heartbeat.stat().st_size
        time.sleep(1.0)
        assert heartbeat.stat().st_size == size, 'GRANDCHILD SURVIVED THE TIMEOUT KILL'
    finally:
        for pid in (pidfile.read_text().split() if pidfile.exists() else []):
            if os.name == 'nt':
                subprocess.run(['taskkill', '/F', '/PID', pid], capture_output=True)
            else:
                try:
                    os.kill(int(pid), 9)
                except OSError:
                    pass


STAMP = ('import os, sys, time\nimport calc\nstart = time.time()\ntime.sleep(1.0)\n'
         "open(os.path.join(sys.argv[1], str(os.getpid())), 'w').write(f'{start} {time.time()}')\n")


def test_jobs_run_at_the_same_time(tmp_path):
    """Two jobs must really overlap: each test run records when it started and ended."""
    repo = make_repo(tmp_path, module='X = 1\n')
    (repo / 'stamp.py').write_text(STAMP)
    run_git(repo, 'add', '-A')
    run_git(repo, 'commit', '-q', '-m', 'checker')
    (repo / 'calc.py').write_text('def v(x):\n    return x < 3\n')  # 2 mutants
    stamps = tmp_path / 'stamps'
    stamps.mkdir()
    done = mutate(repo, tmp_path, '--test-command', f'"{sys.executable}" stamp.py "{stamps}"', '--jobs', '2',
                  '--min-timeout', '30')
    assert done.returncode == 0, done.stderr
    spans = sorted(tuple(map(float, p.read_text().split())) for p in stamps.iterdir())
    assert len(spans) == 3  # the canary exits at the import and writes nothing: one baseline run and two mutant runs
    runs = spans[-2:]
    assert runs[0][1] > runs[1][0], 'THE TWO JOBS RAN ONE AFTER THE OTHER'


@pytest.mark.parametrize('args, mutants', [(['--max-mutants', '1'], '1'), (['--jobs', '64'], '4')])
def test_smallest_cap_and_largest_jobs_are_accepted(tmp_path, args, mutants):
    repo = make_many_repo(tmp_path, 2)  # 4 candidates
    done = mutate(repo, tmp_path, *args)
    assert done.returncode == 0, done.stderr
    assert summary(done.stdout)['mutants'] == mutants
    assert leftovers(tmp_path / 'tmpdir') == []


def test_cap_keeps_a_place_for_every_operator():
    mutants = ([fake('a.py', i, 'comparison') for i in range(1, 21)]
               + [fake('a.py', 30 + i, 'boolean') for i in range(10)]
               + [fake('a.py', 50, 'return'), fake('a.py', 51, 'negate-if'), fake('a.py', 52, 'remove-call'),
                  fake('a.py', 53, 'remove-call')])
    chosen, skipped = om.cap_mutants(mutants, 12)
    counts = {op: sum(m.operator == op for m in chosen) for op in om.OPERATORS}
    assert skipped == len(mutants) - 12
    assert counts['return'] == counts['negate-if'] == 1, f'A LOW-PRIORITY OPERATOR WAS STARVED: {counts}'
    assert counts['remove-call'] == 2  # two places each while there is room
    assert counts['comparison'] >= 2 and counts['boolean'] >= 2
    assert sum(counts.values()) == 12
    tiny, _ = om.cap_mutants(mutants, 3)  # not enough room for every operator: priority decides who gets the place
    assert sorted(m.operator for m in tiny) == ['boolean', 'comparison', 'return']


def test_extra_copies_come_from_the_first_copy_not_the_live_project(tmp_path, monkeypatch):
    repo = make_many_repo(tmp_path, 3)
    real_run, real_copy, copies = om.run_command, om.copy_tree, []
    state = {'baseline_done': False}

    def edit_after_baseline(*args, **kwargs):
        result = real_run(*args, **kwargs)
        if len(args) > 3 and args[3] == om.BASELINE_TIMEOUT_S and result[0] == 0 and not state['baseline_done']:
            (repo / 'late.py').write_text('LATE = 1\n')  # the project is edited while the jobs are being prepared
            (repo / 'calc.py').write_text('def f0(x):\n    return "LATE EDIT"\n')
            state['baseline_done'] = True
        return result

    def recording(root, files, dest):
        real_copy(root, files, dest)
        copies.append((Path(root), Path(dest), (Path(dest) / 'late.py').exists(),
                       (Path(dest) / 'calc.py').read_text()))

    monkeypatch.setattr(om, 'run_command', edit_after_baseline)
    monkeypatch.setattr(om, 'copy_tree', recording)
    monkeypatch.setattr(om, 'tripped', lambda *a, **k: False)  # the tripwire may report the edit; ignored here
    run_inproc(repo, monkeypatch, tmp_path, '--jobs', '3', '--max-mutants', '999')
    assert state['baseline_done'] and len(copies) == 3
    first = copies[0][1]
    for source, dest, has_late, calc in copies[1:]:
        assert source == first, 'EXTRA COPY MADE FROM THE LIVE PROJECT'
        assert not has_late and 'LATE EDIT' not in calc, 'LATE EDIT REACHED A COPY'


def test_help_says_when_to_use_one_job():
    done = subprocess.run([sys.executable, '-I', str(TOOL), '--help'], capture_output=True, text=True)
    text = ' '.join(done.stdout.split())
    assert '--jobs 1 when the tests share outside state' in text and 'full copy of the project' in text


# ------------------------------------------------------------------------------------------------ Job Object race
# The child must be in the job before it runs any code (CREATE_SUSPENDED, assign, resume). Tests:
#   grandchild spawned at the first instruction ... test_grandchild_spawned_at_the_first_instruction_dies_with_the_job
#   assign fails: no suspended child left ......... test_failed_assign_kills_the_suspended_child_and_falls_back
#   resume fails: no suspended child left ......... test_failed_resume_kills_the_suspended_child_and_raises

FIRST_INSTRUCTION = ("import subprocess, sys, time\n"
                     "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
                     "open(sys.argv[1], 'w').write(str(g.pid))\ntime.sleep(600)\n")
windows_only = pytest.mark.skipif(os.name != 'nt', reason='Job Objects are Windows only')


def pid_alive(pid):
    out = subprocess.run(['tasklist', '/FI', f'PID eq {pid}', '/NH'], capture_output=True, text=True).stdout
    return str(pid) in out


@windows_only
def test_grandchild_spawned_at_the_first_instruction_dies_with_the_job(tmp_path, monkeypatch):
    """The race: between Popen and AssignProcessToJobObject the child could already spawn a grandchild outside the
    job. The assign call is slowed down by 1 s (the window made wide and deterministic): a child that already runs
    spawns its grandchild inside that window; a child created suspended cannot."""
    real_assign = om._kernel32.AssignProcessToJobObject

    def slow_assign(job, process):
        time.sleep(1.0)
        return real_assign(job, process)

    monkeypatch.setattr(om._kernel32, 'AssignProcessToJobObject', slow_assign, raising=False)
    script, pidfile = tmp_path / 'first.py', tmp_path / 'grandchild.pid'
    script.write_text(FIRST_INSTRUCTION)
    try:
        code, _ = om.run_command([sys.executable, str(script), str(pidfile)], str(tmp_path), os.environ.copy(),
                                 3.0, False)  # no pipe: an escaped grandchild must not block the kill
        assert code is None  # timed out: the whole tree was killed
        pid = int(pidfile.read_text())
        time.sleep(0.5)
        assert not pid_alive(pid), 'GRANDCHILD ESCAPED THE JOB OBJECT'
    finally:
        if pidfile.exists():
            subprocess.run(['taskkill', '/F', '/PID', pidfile.read_text()], capture_output=True)


class RecordingPopen(subprocess.Popen):
    made = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        RecordingPopen.made.append(self)


@windows_only
def test_failed_assign_kills_the_suspended_child_and_falls_back(tmp_path, monkeypatch):
    RecordingPopen.made = []
    monkeypatch.setattr(om.subprocess, 'Popen', RecordingPopen)
    monkeypatch.setattr(om, '_assign_to_job', lambda job, proc: False)
    code, out = om.run_command([sys.executable, '-c', 'print("ran")'], str(tmp_path), os.environ.copy(), 30.0, True)
    assert len(RecordingPopen.made) == 2
    suspended = RecordingPopen.made[0]
    assert suspended.poll() is not None, 'SUSPENDED CHILD LEFT BEHIND'
    assert code == 0 and out.strip() == 'ran'  # the documented fallback: started again without a job


@windows_only
def test_failed_resume_kills_the_suspended_child_and_raises(tmp_path, monkeypatch):
    RecordingPopen.made = []
    monkeypatch.setattr(om.subprocess, 'Popen', RecordingPopen)

    def broken_resume(proc):
        raise OSError('resume failed')

    monkeypatch.setattr(om, '_resume_process', broken_resume)
    with pytest.raises(OSError, match='resume failed'):
        om.run_command([sys.executable, '-c', 'print("ran")'], str(tmp_path), os.environ.copy(), 30.0, True)
    assert len(RecordingPopen.made) == 1 and RecordingPopen.made[0].poll() is not None, \
        'SUSPENDED CHILD LEFT BEHIND'


# ------------------------------------------------------------------------------------------------ Job Object cleanup
# Review minors: handles never leak, an interrupted spawn leaves nothing, error paths of the Windows helpers.
#   Popen raises after the job exists ........ test_failed_launch_closes_the_job_handle
#   exception inside the assign .............. test_exception_while_assigning_kills_the_suspended_child
#   exception after a successful resume ...... test_exception_after_resume_does_not_hang_on_a_pipe_holding_grandchild
#   handles per run .......................... test_no_handle_is_leaked_by_any_path
#   OpenProcess / snapshot failures .......... test_open_process_failure_falls_back_without_a_job,
#                                              test_snapshot_failure_kills_the_child_and_raises


def handle_count():
    count = ctypes.c_ulong()
    ctypes.WinDLL('kernel32').GetProcessHandleCount(ctypes.c_void_p(-1), ctypes.byref(count))
    return count.value


def run_pass(tmp_path, capture=True):
    return om.run_command([sys.executable, '-c', 'pass'], str(tmp_path), os.environ.copy(), 30.0, capture)


@windows_only
def test_no_handle_is_leaked_by_any_path(tmp_path, monkeypatch):
    def broken(*args):
        raise OSError('x')

    paths = {'ok': lambda: run_pass(tmp_path),
             'assign fails': lambda: (monkeypatch.setattr(om, '_assign_to_job', lambda j, p: False), run_pass(tmp_path),
                                      monkeypatch.undo()),
             'resume fails': lambda: (monkeypatch.setattr(om, '_resume_process', broken), run_pass(tmp_path),
                                      monkeypatch.undo()),
             'no such exe': lambda: om.run_command([str(tmp_path / 'no-such.exe')], str(tmp_path),
                                                   os.environ.copy(), 30.0, True)}
    for label, path in paths.items():
        try:
            path()
        except OSError:
            pass
        before = handle_count()
        for _ in range(15):
            try:
                path()
            except OSError:
                pass
        assert handle_count() - before <= 2, f'HANDLE LEAK on path: {label}'  # 15 leaks would show as +15 or more


@windows_only
def test_failed_launch_closes_the_job_handle(tmp_path):
    closed = []
    real_close = om._kernel32.CloseHandle
    om._kernel32.CloseHandle = lambda h: (closed.append(h), real_close(h))[1]
    try:
        with pytest.raises(OSError):
            om.run_command([str(tmp_path / 'no-such.exe')], str(tmp_path), os.environ.copy(), 30.0, True)
    finally:
        om._kernel32.CloseHandle = real_close
    assert closed, 'JOB HANDLE NOT CLOSED AFTER A FAILED LAUNCH'


@windows_only
def test_exception_while_assigning_kills_the_suspended_child(tmp_path, monkeypatch):
    RecordingPopen.made = []
    monkeypatch.setattr(om.subprocess, 'Popen', RecordingPopen)

    def interrupted(job, proc):
        raise KeyboardInterrupt

    monkeypatch.setattr(om, '_assign_to_job', interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_pass(tmp_path)
    assert len(RecordingPopen.made) == 1 and RecordingPopen.made[0].poll() is not None, \
        'SUSPENDED CHILD LEFT BEHIND'


@windows_only
def test_exception_after_resume_does_not_hang_on_a_pipe_holding_grandchild(tmp_path, monkeypatch):
    import threading
    script, pidfile = tmp_path / 'first.py', tmp_path / 'grandchild.pid'
    script.write_text(FIRST_INSTRUCTION)
    real_resume = om._resume_process

    def resume_then_fail(proc):
        real_resume(proc)
        time.sleep(1.5)  # the child runs and its grandchild holds the captured pipe
        raise KeyboardInterrupt

    monkeypatch.setattr(om, '_resume_process', resume_then_fail)
    outcome = {}

    def go():
        try:
            om.run_command([sys.executable, str(script), str(pidfile)], str(tmp_path), os.environ.copy(), 60.0, True)
        except BaseException as error:
            outcome['error'] = type(error).__name__

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    thread.join(20)
    try:
        assert not thread.is_alive(), 'HANG: run_command blocked on a pipe held by a grandchild'
        assert outcome == {'error': 'KeyboardInterrupt'}
        assert not pid_alive(int(pidfile.read_text()))
    finally:
        if pidfile.exists():
            subprocess.run(['taskkill', '/F', '/PID', pidfile.read_text()], capture_output=True)


@windows_only
def test_open_process_failure_falls_back_without_a_job(tmp_path, monkeypatch):
    RecordingPopen.made = []
    monkeypatch.setattr(om.subprocess, 'Popen', RecordingPopen)
    monkeypatch.setattr(om._kernel32, 'OpenProcess', lambda *args: 0, raising=False)
    code, _ = run_pass(tmp_path)
    assert code == 0 and len(RecordingPopen.made) == 2
    assert RecordingPopen.made[0].poll() is not None and RecordingPopen.made[0].returncode != 0, \
        'FIRST CHILD RAN OR IS STILL SUSPENDED'
    assert RecordingPopen.made[1].returncode == 0


@windows_only
def test_snapshot_failure_kills_the_child_and_raises(tmp_path, monkeypatch):
    RecordingPopen.made = []
    monkeypatch.setattr(om.subprocess, 'Popen', RecordingPopen)
    monkeypatch.setattr(om._kernel32, 'CreateToolhelp32Snapshot', lambda *args: om.INVALID_HANDLE_VALUE,
                        raising=False)
    with pytest.raises(OSError):
        run_pass(tmp_path)
    assert len(RecordingPopen.made) == 1 and RecordingPopen.made[0].poll() is not None
