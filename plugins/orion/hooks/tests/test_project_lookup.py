"""Finding the project's `.claude/orion.json` from a subfolder (orion-run, orion-round, project_lookup).

Threat table (inputs: the current folder, CLAUDE_PROJECT_DIR, the files found on the way up):
| Input | Who controls it | Worst value tested | Threat | Defense | Result |
| current folder | user or agent | a folder under home with no project file | a project borrows the user's own file | home is never a project; samefile check | no project file used |
| ancestor `.claude/orion.json` | user, a downloaded repo | a file beyond the checkout root | foreign rules applied | walk ends at the folder holding .git | the farther file is not used |
| nearest file | user | malformed JSON, with a valid file farther up | note skipped, farther file silently used | nearest by existence, not validity | the note of the nearest file is shown |
| current folder | OS | deleted folder, drive root, a link | a crash | every failure falls back to the folder | the run goes on |
| CLAUDE_PROJECT_DIR | Claude Code | set, with a different file above cwd | override ignored | it wins, no walk | its folder is used |
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HOOKS))
import orion_run  # noqa: E402
import project_lookup  # noqa: E402

PYTHON = getattr(sys, '_base_executable', sys.executable)
RUN = str(HOOKS / 'orion_run.py')
ROUND = str(HOOKS / 'orion_round.py')
IS_WINDOWS = os.name == 'nt'
HEAVY_WORD = 'heavyword'


def write_project_file(folder, data):
    target = Path(folder) / '.claude' / 'orion.json'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')
    return target


@pytest.fixture
def clean_env(monkeypatch, isolated_run_home):
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    return isolated_run_home


def make_tree(tmp_path):
    project = tmp_path / 'project'
    sub = project / 'software' / 'pkg'
    sub.mkdir(parents=True)
    write_project_file(project, {'heavy_commands': [HEAVY_WORD]})
    return project, sub


def found(monkeypatch, cwd):
    monkeypatch.chdir(cwd)
    return Path(project_lookup.find_project_dir())


def same(a, b):
    return os.path.samefile(a, b)


# ---------------------------------------------------------------------------------------------------- unit: the walk

def test_from_a_subfolder_the_nearest_ancestor_with_the_file_is_the_project(clean_env, tmp_path, monkeypatch):
    project, sub = make_tree(tmp_path)
    assert same(found(monkeypatch, sub), project)
    assert same(found(monkeypatch, project), project)


def test_the_nearest_file_wins_over_a_farther_one(clean_env, tmp_path, monkeypatch):
    project, sub = make_tree(tmp_path)
    inner = project / 'software'
    write_project_file(inner, {})
    assert same(found(monkeypatch, sub), inner)


def test_no_file_anywhere_keeps_the_current_folder(clean_env, tmp_path, monkeypatch):
    sub = tmp_path / 'plain' / 'deep'
    sub.mkdir(parents=True)
    assert same(found(monkeypatch, sub), sub)


def test_claude_project_dir_wins_even_with_a_closer_file(clean_env, tmp_path, monkeypatch):
    project, sub = make_tree(tmp_path)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(elsewhere))
    monkeypatch.chdir(sub)
    assert project_lookup.find_project_dir() == str(elsewhere)


def test_an_empty_claude_project_dir_does_not_count_as_set(clean_env, tmp_path, monkeypatch):
    project, sub = make_tree(tmp_path)
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', '')
    assert same(found(monkeypatch, sub), project)


def test_the_user_file_in_home_is_never_the_projects_file(clean_env, tmp_path, monkeypatch):
    home = clean_env
    write_project_file(home, {'heavy_run_mode': 'slots'})
    work = home / 'code' / 'noproject' / 'src'
    work.mkdir(parents=True)
    assert same(found(monkeypatch, work), work)
    assert same(found(monkeypatch, home), home)


def test_the_real_home_file_is_excluded_even_when_run_home_points_elsewhere(clean_env, tmp_path, monkeypatch):
    real_home = tmp_path / 'realhome'
    write_project_file(real_home, {'heavy_run_mode': 'serial'})
    work = real_home / 'code' / 'src'
    work.mkdir(parents=True)
    monkeypatch.setenv('HOME', str(real_home))
    monkeypatch.setenv('USERPROFILE', str(real_home))
    assert same(found(monkeypatch, work), work)


def test_a_project_under_home_without_its_own_file_stays_without_one(clean_env, tmp_path, monkeypatch):
    home = clean_env
    write_project_file(home, {})
    project = home / 'code' / 'proj'
    (project / 'sub').mkdir(parents=True)
    (project / '.git').mkdir()
    assert same(found(monkeypatch, project / 'sub'), project / 'sub')


def test_a_project_file_that_is_a_link_to_the_user_file_is_skipped(clean_env, tmp_path, monkeypatch):
    home = clean_env
    user_file = write_project_file(home, {})
    project = tmp_path / 'proj'
    (project / '.claude').mkdir(parents=True)
    try:
        os.link(user_file, project / '.claude' / 'orion.json')  # a hard link: the same file under another name
    except OSError:
        pytest.skip('hard links are not available here')
    sub = project / 'sub'
    sub.mkdir()
    assert same(found(monkeypatch, sub), sub)


def test_the_walk_ends_at_the_git_root_of_the_checkout(clean_env, tmp_path, monkeypatch):
    outer = tmp_path / 'outer'
    checkout = outer / 'wt'
    sub = checkout / 'software'
    sub.mkdir(parents=True)
    write_project_file(outer, {})  # a farther file around the checkout
    (checkout / '.git').write_text('gitdir: elsewhere', encoding='utf-8')  # a worktree: .git is a file
    assert same(found(monkeypatch, sub), sub)  # no file inside the checkout: the farther one is not borrowed
    write_project_file(checkout, {})
    assert same(found(monkeypatch, sub), checkout)  # the git root itself is still checked


def test_a_broken_nearest_file_is_still_the_projects_file(clean_env, tmp_path, monkeypatch):
    project, sub = make_tree(tmp_path)
    inner = project / 'software'
    write_project_file(inner, '{not json')
    assert same(found(monkeypatch, sub), inner)  # not skipped in favour of the valid farther file


def test_an_orion_json_that_is_a_folder_is_not_a_file(clean_env, tmp_path, monkeypatch):
    project, sub = make_tree(tmp_path)
    (project / 'software' / '.claude' / 'orion.json').mkdir(parents=True)
    assert same(found(monkeypatch, sub), project)


def test_a_deleted_current_folder_never_crashes_the_lookup(clean_env, tmp_path, monkeypatch):
    monkeypatch.setattr(os, 'getcwd', lambda: str(tmp_path / 'gone' / 'deeper'))
    assert project_lookup.find_project_dir() == str(tmp_path / 'gone' / 'deeper')


def test_an_os_error_in_the_walk_falls_back_to_the_current_folder(clean_env, tmp_path, monkeypatch):
    project, sub = make_tree(tmp_path)
    monkeypatch.chdir(sub)
    monkeypatch.setattr(os.path, 'realpath', lambda p: (_ for _ in ()).throw(OSError('boom')))
    assert project_lookup.find_project_dir() == os.getcwd()


def test_the_filesystem_root_ends_the_walk(clean_env, monkeypatch):
    root = Path(os.path.abspath(os.sep))
    assert project_lookup._nearest_with_file(str(root), [str(root / 'no-such-home')]) in (None, str(root))


@pytest.mark.skipif(not IS_WINDOWS, reason='UNC paths')
def test_a_unc_style_start_does_not_crash(clean_env, monkeypatch):
    assert project_lookup._nearest_with_file('\\\\localhost\\C$\\nonexistent-orion-test', [str(clean_env)]) is None


def test_a_link_as_the_current_folder_is_walked_where_it_lives(clean_env, tmp_path, monkeypatch):
    project, sub = make_tree(tmp_path)
    link = tmp_path / 'link'
    try:
        os.symlink(sub, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        if not IS_WINDOWS:
            pytest.skip('no symlinks')
        done = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(sub)], capture_output=True)
        if done.returncode != 0:
            pytest.skip('no junctions')
    assert same(found(monkeypatch, link), project)


# ------------------------------------------------------------------------------- orion-run: shared folder, real CLI

def cli_env(**extra):
    env = {k: v for k, v in os.environ.items() if k != 'CLAUDE_PROJECT_DIR'}
    env.update(extra)
    return env


def run_cli(cwd, *command, env=None, wait=''):
    argv = [PYTHON, '-I', RUN, '--poll', '0.1', '--wait-max', '1', '--', *command]
    done = subprocess.run(argv, cwd=cwd, env=env or cli_env(), capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout, done.stderr


def rows(home):
    path = Path(home) / '.claude' / 'state' / 'orion-run.jsonl'
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


def slots_home(home):
    write_project_file(home, {'heavy_run_mode': 'slots', 'cpu_slots': min(4, os.cpu_count() or 1)})


def test_cli_from_a_subfolder_applies_the_projects_heavy_commands(isolated_run_home, tmp_path):
    slots_home(isolated_run_home)
    project, sub = make_tree(tmp_path)
    code, _out, err = run_cli(sub, PYTHON, '-c', 'pass', HEAVY_WORD)
    assert code == 0, err
    row = rows(isolated_run_home)[-1]
    assert row['reason'] == 'a heavy command of this project' and row['exclusive'] is True


def test_cli_from_the_project_root_matches_a_subfolder_run(isolated_run_home, tmp_path):
    slots_home(isolated_run_home)
    project, sub = make_tree(tmp_path)
    run_cli(project, PYTHON, '-c', 'pass', HEAVY_WORD)
    run_cli(sub, PYTHON, '-c', 'pass', HEAVY_WORD)
    first, second = rows(isolated_run_home)
    assert first['reason'] == second['reason'] == 'a heavy command of this project'


def test_cli_from_a_subfolder_applies_the_projects_serial_mode(isolated_run_home, tmp_path):
    slots_home(isolated_run_home)
    project, sub = make_tree(tmp_path)
    write_project_file(project, {'heavy_run_mode': 'serial'})
    code, _out, err = run_cli(sub, PYTHON, '-c', 'pass')
    assert code == 0, err
    assert rows(isolated_run_home)[-1]['mode'] == 'serial'


def test_cli_note_of_a_broken_nearest_file_is_shown_from_a_subfolder(isolated_run_home, tmp_path):
    project, sub = make_tree(tmp_path)
    write_project_file(project / 'software', '{not json')
    code, _out, err = run_cli(sub, PYTHON, '-c', 'pass')
    assert code == 0 and 'is not valid JSON' in err and str(project / 'software') in err


def test_cli_a_project_under_home_without_a_file_gets_no_project_settings(isolated_run_home, tmp_path):
    write_project_file(isolated_run_home, {'heavy_run_mode': 'serial', 'heavy_commands': [HEAVY_WORD]})
    work = isolated_run_home / 'code' / 'proj' / 'src'
    work.mkdir(parents=True)
    code, _out, err = run_cli(work, PYTHON, '-c', 'pass', HEAVY_WORD)
    assert code == 0, err
    assert err.count('orion.json') == 0


def test_cli_claude_project_dir_still_wins(isolated_run_home, tmp_path):
    slots_home(isolated_run_home)
    project, sub = make_tree(tmp_path)
    other = tmp_path / 'other'
    write_project_file(other, {'heavy_run_mode': 'serial'})
    code, _out, err = run_cli(sub, PYTHON, '-c', 'pass', HEAVY_WORD, env=cli_env(CLAUDE_PROJECT_DIR=str(other)))
    assert code == 0, err
    assert rows(isolated_run_home)[-1]['mode'] == 'serial'


def test_load_run_settings_reads_settings_and_project_config_from_one_folder(clean_env, tmp_path, monkeypatch):
    slots_home(clean_env)
    project, sub = make_tree(tmp_path)
    write_project_file(project, {'heavy_run_mode': 'serial', 'heavy_commands': [HEAVY_WORD]})
    monkeypatch.chdir(sub)
    settings, config = orion_run.load_run_settings()
    assert settings.heavy_run_mode == 'serial' and config.get('heavy_commands') == [HEAVY_WORD]


# --------------------------------------------------------------------------------------------------- orion-round

def test_orion_round_from_a_subfolder_looks_for_the_log_in_the_project(clean_env, tmp_path):
    project, sub = make_tree(tmp_path)
    write_project_file(project, {'rounds_log': 'logs/rounds.csv'})  # only the project's file says where the log is
    done = subprocess.run([PYTHON, '-I', ROUND, 'abbbb', '--level', 'low'], cwd=sub, env=cli_env(),
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 1
    named = done.stderr.replace('\\', '/')
    assert str(project).replace('\\', '/') + '/logs/rounds.csv' in named, done.stderr
    assert not (sub / 'ROUNDS.csv').exists() and not (sub / 'logs').exists()


# ------------------------------------------------------------------------------ git worktrees (round 1, finding 1)

def git_env():
    return {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}


def git(cwd, *args):
    subprocess.run(['git', '-c', 'user.name=x', '-c', 'user.email=x@x', *args], cwd=cwd, env=git_env(), check=True,
                   capture_output=True)


def make_main_with_worktree(base, ignored=True):
    """A real repository whose `.claude/orion.json` is git-ignored (or tracked), and a real worktree of it."""
    main = base / 'main'
    (main / 'software').mkdir(parents=True)
    (main / 'software' / 'a.py').write_text('', encoding='utf-8')
    if ignored:
        (main / '.gitignore').write_text('.claude/\n', encoding='utf-8')
    write_project_file(main, {'heavy_commands': [HEAVY_WORD]})
    git(main, 'init', '-q')
    git(main, 'add', '-A')
    git(main, 'commit', '-qm', 'x')
    wt = base / 'wt'
    git(main, 'worktree', 'add', '-q', str(wt))
    return main, wt


def test_a_worktree_with_an_ignored_project_file_uses_the_main_checkout(clean_env, tmp_path, monkeypatch):
    main, wt = make_main_with_worktree(tmp_path, ignored=True)
    assert not (wt / '.claude').exists()
    assert same(found(monkeypatch, wt / 'software'), main)
    assert same(found(monkeypatch, wt), main)


def test_a_worktree_inside_the_main_checkout_uses_the_main_checkout(clean_env, tmp_path, monkeypatch):
    main, _wt = make_main_with_worktree(tmp_path, ignored=True)
    inner = main / '.claude' / 'worktrees' / 'w1'
    git(main, 'worktree', 'add', '-q', str(inner))
    (inner / 'software').mkdir(exist_ok=True)
    assert same(found(monkeypatch, inner / 'software'), main)


def test_the_worktrees_own_file_wins_over_the_main_checkouts(clean_env, tmp_path, monkeypatch):
    main, wt = make_main_with_worktree(tmp_path, ignored=True)
    write_project_file(wt, {})
    assert same(found(monkeypatch, wt / 'software'), wt)


def test_a_tracked_file_is_found_in_the_worktree_itself(clean_env, tmp_path, monkeypatch):
    main, wt = make_main_with_worktree(tmp_path, ignored=False)
    assert (wt / '.claude' / 'orion.json').is_file()
    assert same(found(monkeypatch, wt / 'software'), wt)


def test_a_main_checkout_that_is_the_home_folder_is_not_a_project(clean_env, tmp_path, monkeypatch):
    home = clean_env
    write_project_file(home, {'heavy_commands': [HEAVY_WORD]})
    (home / 'a.txt').write_text('x', encoding='utf-8')
    git(home, 'init', '-q')
    git(home, 'add', 'a.txt')
    git(home, 'commit', '-qm', 'x')
    wt = tmp_path / 'wt-of-home'
    git(home, 'worktree', 'add', '-q', str(wt))
    (wt / 'sub').mkdir()
    assert same(found(monkeypatch, wt / 'sub'), wt / 'sub')


def fake_worktree(tmp_path, pointer, common=None, name='gitdir-x'):
    """A main checkout with a project file, and a folder whose `.git` file says `pointer` (made by hand)."""
    main = tmp_path / 'fmain'
    (main / '.git' / 'worktrees' / name).mkdir(parents=True)
    write_project_file(main, {})
    if common is not None:
        (main / '.git' / 'worktrees' / name / 'commondir').write_text(common, encoding='utf-8')
    wt = tmp_path / 'fwt'
    (wt / 'sub').mkdir(parents=True)
    (wt / '.git').write_bytes(pointer if isinstance(pointer, bytes) else pointer.encode('utf-8'))
    return main, wt


def test_relative_gitdir_and_commondir_are_followed(clean_env, tmp_path, monkeypatch):
    main, wt = fake_worktree(tmp_path, 'gitdir: ../fmain/.git/worktrees/gitdir-x\n', common='../..\n')
    assert same(found(monkeypatch, wt / 'sub'), main)


def test_absolute_gitdir_and_commondir_are_followed(clean_env, tmp_path, monkeypatch):
    main, wt = fake_worktree(tmp_path, '', common='')
    gitdir = main / '.git' / 'worktrees' / 'gitdir-x'
    (gitdir / 'commondir').write_text(str(main / '.git'), encoding='utf-8')
    (wt / '.git').write_text('gitdir: %s\n' % gitdir, encoding='utf-8')
    assert same(found(monkeypatch, wt / 'sub'), main)


def test_a_submodule_is_not_changed(clean_env, tmp_path, monkeypatch):
    main, wt = fake_worktree(tmp_path, 'gitdir: ../fmain/.git/worktrees/gitdir-x\n', common=None)  # no commondir
    assert same(found(monkeypatch, wt / 'sub'), wt / 'sub')


@pytest.mark.parametrize('pointer', [
    b'', b'gitdir:', b'gitdir: \n', b'not a pointer', b'\xff\xfe\x00\x01', b'gitdir: ' + b'x' * 5000,
    b'gitdir: ../nowhere/at/all\n', b'gitdir: \x00\x00'])
def test_a_broken_git_file_means_no_file_found_never_an_error(clean_env, tmp_path, monkeypatch, pointer):
    main, wt = fake_worktree(tmp_path, pointer, common='../..\n')
    assert same(found(monkeypatch, wt / 'sub'), wt / 'sub')


@pytest.mark.parametrize('common', ['', '\n', 'nowhere\n', '..\n', '\x00\x00', 'x' * 5000])
def test_a_broken_commondir_means_no_file_found_never_an_error(clean_env, tmp_path, monkeypatch, common):
    main, wt = fake_worktree(tmp_path, 'gitdir: ../fmain/.git/worktrees/gitdir-x\n', common=common)
    assert same(found(monkeypatch, wt / 'sub'), wt / 'sub')


def test_a_commondir_that_is_a_folder_is_not_an_error(clean_env, tmp_path, monkeypatch):
    main, wt = fake_worktree(tmp_path, 'gitdir: ../fmain/.git/worktrees/gitdir-x\n')
    (main / '.git' / 'worktrees' / 'gitdir-x' / 'commondir').mkdir()
    assert same(found(monkeypatch, wt / 'sub'), wt / 'sub')


def test_a_commondir_not_named_dot_git_is_refused(clean_env, tmp_path, monkeypatch):
    main, wt = fake_worktree(tmp_path, 'gitdir: ../fmain/.git/worktrees/gitdir-x\n', common='../../..\n')  # -> fmain
    write_project_file(tmp_path, {})  # beside fmain: it would be used if the name `.git` were not checked
    assert same(found(monkeypatch, wt / 'sub'), wt / 'sub')


def test_the_cli_from_a_worktree_subfolder_applies_the_main_checkouts_ignored_file(isolated_run_home, tmp_path):
    slots_home(isolated_run_home)
    main, wt = make_main_with_worktree(tmp_path, ignored=True)
    code, _out, err = run_cli(wt / 'software', PYTHON, '-c', 'pass', HEAVY_WORD)
    assert code == 0, err
    row = rows(isolated_run_home)[-1]
    assert row['reason'] == 'a heavy command of this project' and row['exclusive'] is True


# ------------------------------------------------------------------------- no home variable (round 1, finding 2)

NO_HOME = ('USERPROFILE', 'HOMEPATH', 'HOMEDRIVE', 'HOME')


def no_home_env(**extra):
    env = cli_env(**extra)
    for name in NO_HOME:
        env.pop(name, None)
    return env


def test_a_missing_home_does_not_stop_the_lookup(clean_env, tmp_path, monkeypatch):
    project, sub = make_tree(tmp_path)

    def no_home():
        raise RuntimeError('Could not determine home directory.')
    monkeypatch.setattr(Path, 'home', staticmethod(no_home))
    assert same(found(monkeypatch, sub), project)
    assert project_lookup._homes() == [os.path.realpath(str(clean_env))]


def test_orion_round_without_a_home_variable_has_no_traceback_and_finds_the_project(isolated_run_home, tmp_path):
    project, sub = make_tree(tmp_path)
    write_project_file(project, {'rounds_log': 'logs/rounds.csv'})
    done = subprocess.run([PYTHON, '-I', ROUND, 'abbbb', '--level', 'low'], cwd=sub, env=no_home_env(),
                          capture_output=True, text=True, timeout=60)
    assert 'Traceback' not in done.stderr and done.returncode == 1, done.stderr
    assert str(project).replace('\\', '/') + '/logs/rounds.csv' in done.stderr.replace('\\', '/')


def test_orion_run_without_a_home_variable_keeps_the_projects_rules(isolated_run_home, tmp_path):
    slots_home(isolated_run_home)
    project, sub = make_tree(tmp_path)
    code, _out, err = run_cli(sub, PYTHON, '-c', 'pass', HEAVY_WORD, env=no_home_env())
    assert code == 0 and 'Traceback' not in err, err
    assert rows(isolated_run_home)[-1]['reason'] == 'a heavy command of this project'


# ------------------------------------------------------------------------------------ small gaps (round 1, finding 4)

def test_a_run_home_that_does_not_exist_is_harmless(clean_env, tmp_path, monkeypatch):
    project, sub = make_tree(tmp_path)
    monkeypatch.setenv('ORION_RUN_HOME', str(tmp_path / 'no' / 'such' / 'home'))
    assert same(found(monkeypatch, sub), project)


def test_an_empty_run_home_is_not_the_current_folder(clean_env, tmp_path, monkeypatch):
    project, sub = make_tree(tmp_path)
    monkeypatch.setenv('ORION_RUN_HOME', '')
    monkeypatch.chdir(sub)
    homes = project_lookup._homes()
    assert os.path.realpath(str(sub)) not in homes and '' not in homes and len(homes) <= 1
    assert same(project_lookup.find_project_dir(), project)


def test_same_compares_missing_paths_by_their_spelling(tmp_path):
    missing = tmp_path / 'not' / 'there'
    assert project_lookup._same(str(missing), str(missing) + os.sep + '.')
    assert not project_lookup._same(str(missing), str(tmp_path / 'not' / 'other'))


UNREADABLE_CWD = '''
import os, sys
sys.path.insert(0, sys.argv[1])
import orion_run
real = os.getcwd
def gone():
    if 'ntpath' in sys._getframe(1).f_code.co_filename:
        return real()  # Windows path functions ask for it; POSIX ones do not for absolute paths
    raise FileNotFoundError(2, 'No such file or directory')
os.getcwd = gone
sys.exit(orion_run.main(['--poll', '0.1', '--wait-max', '1', '--', sys.executable, '-c', 'print(12345)']))
'''


def test_orion_run_in_slots_mode_runs_the_command_when_the_current_folder_was_deleted(isolated_run_home, tmp_path):
    slots_home(isolated_run_home)
    done = subprocess.run([PYTHON, '-I', '-c', UNREADABLE_CWD, str(HOOKS)], cwd=tmp_path, env=cli_env(),
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and '12345' in done.stdout, done.stderr
    assert 'serial mode is used' in done.stderr


def test_orion_run_project_dir_falls_back_when_the_lookup_fails(clean_env, tmp_path, monkeypatch):
    def broken():
        raise RuntimeError('boom')
    monkeypatch.setattr(project_lookup, 'find_project_dir', broken)
    monkeypatch.chdir(tmp_path)
    assert same(orion_run.project_dir(), tmp_path)
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(tmp_path / 'given'))
    assert orion_run.project_dir() == str(tmp_path / 'given')
