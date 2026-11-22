"""The orion-mutate CLI (hooks/orion_mutate.py, bin/orion-mutate*).

Guards, each against a tiny git repository built in tmp_path:
  * only lines added or changed since --base are mutated; untracked Python files count as fully new;
  * at most --per-line mutants per line, operators taken in priority order; arid lines are skipped;
  * a weak test lets a mutant survive (reported as file:line operator before -> after); a strong one kills it;
  * a timeout counts as killed; a red baseline stops the run (exit 1); an unsupported language is said clearly;
  * the project stays byte-identical and no temp folder is left;
  * threat table, one test per row: junction/symlink/hard link in the project and in the copy, temp folder inside
    the project, bad or option-like --base, --json over an existing file, read-only and locked files, an interrupted
    run, deleting a folder that is not ours.
Scripts run as processes (python -I), as the wrapper runs them.
"""
import hashlib
import json
import os
import subprocess
import sys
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
    assert om.canary_is_red(work, Path('calc.py'), [sys.executable, '-c', 'raise SystemExit(1)'], env) is False
    assert om.canary_is_red(work, Path('calc.py'), [sys.executable, '-c', 'raise SystemExit(99)'], env) is False
    assert om.canary_is_red(work, Path('calc.py'), [sys.executable, '-c', 'pass'], env) is False
    assert om.canary_is_red(work, Path('calc.py'), [sys.executable, '-I', '-c', 'import calc'], env) is False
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
