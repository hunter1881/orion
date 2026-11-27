"""orion-mutate for C# (Stryker.NET) and JavaScript/TypeScript (StrykerJS): hooks/orion_mutate_stryker.py.

Three layers:
  * pure functions (counting, summary, cap, spans, planning) against recorded report fixtures: no tool needed;
  * the whole CLI in-process with a fake tool runner (`run_command` replaced): command shape, exit codes, temp copy,
    mixed languages, the project left untouched;
  * real tools, skipped when they are missing: `dotnet` with a restorable Stryker.NET local tool, and `node` with a
    node_modules that holds StrykerJS + vitest (path in ORION_STRYKER_JS_MODULES).

Threat table (one test per row; asset = the project tree, hashed before and after):
  * --base ref that is HEAD / an option / a range: never passed to a tool (spans come from git diff) and rejected
    by the existing ref check (tests of orion_mutate);
  * changed file path with spaces or glob characters: kept as one argument / skipped, never split;
  * tool missing (dotnet, node, dotnet-stryker, @stryker-mutator/core): exit 2 with the local install command;
  * hung tool: killed at --engine-timeout, exit 2;
  * red baseline of the tool: exit 1; any other crash: exit 2 with the output tail;
  * report with unexpected statuses: never counted as killed;
  * the tool writing into the project: the tripwire and the byte comparison below.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PLUGIN / 'hooks'))
import orion_mutate as om  # noqa: E402
import orion_mutate_stryker as st  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / 'fixtures'
GIT = ['git', '-c', 'user.email=t@t', '-c', 'user.name=t']
NET_FIXTURE = json.loads((FIXTURES / 'stryker-net-report.json').read_text(encoding='utf-8'))
JS_FIXTURE = json.loads((FIXTURES / 'stryker-js-report.json').read_text(encoding='utf-8'))
REAL_RUN_COMMAND = om.run_command
OWNED = '.orion-stryker-out/mutation.json'  # where the wrapper config sends the StrykerJS report


def git(cwd, *args):
    subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True)


def tree_hash(root):
    digest = hashlib.sha256()
    for path in sorted(p for p in Path(root).rglob('*') if p.is_file() and '.git' not in p.parts
                       and 'node_modules' not in p.parts):
        digest.update(str(path.relative_to(root)).encode() + path.read_bytes())
    return digest.hexdigest()


def write(repo, rel, text):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8', newline='')


def commit(repo):
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'base')


CALC = 'namespace Lib;\n\npublic static class Calc\n{\n    public static bool IsBig(int a)\n    {\n        return a > 10;\n    }\n}\n'
LIB_CSPROJ = '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>'
TESTS_CSPROJ = ('<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="Microsoft.NET.Test.Sdk" '
                'Version="17.0.0" /><ProjectReference Include="..\\Lib\\Lib.csproj" /></ItemGroup></Project>')
MANIFEST = '{"version": 1, "isRoot": true, "tools": {"dotnet-stryker": {"version": "5.1.0", "commands": ["dotnet-stryker"]}}}'


def make_net_repo(tmp_path, manifest=True):
    repo = tmp_path / 'net repo'
    write(repo, 'Lib/Lib.csproj', LIB_CSPROJ)
    write(repo, 'Lib/Calc.cs', CALC)
    write(repo, 'Tests/Tests.csproj', TESTS_CSPROJ)
    write(repo, 'Tests/CalcTests.cs', 'public class CalcTests { }\n')
    if manifest:
        write(repo, '.config/dotnet-tools.json', MANIFEST)
    write(repo, '.gitignore', 'bin/\nobj/\nnode_modules/\n')
    git(tmp_path, 'init', '-q', str(repo))
    commit(repo)
    write(repo, 'Lib/Calc.cs', CALC.replace('a > 10', 'a > 10 && a < 1000'))
    return repo


PACKAGE = '{"name": "p", "devDependencies": {"vitest": "^5.0.0"}}'


def make_js_repo(tmp_path, package=PACKAGE, with_tool=True, name='js repo', config=None):
    repo = tmp_path / name
    write(repo, 'package.json', package)
    write(repo, 'src/my calc.ts', 'export const a = 1;\nexport const big = (x: number) => x > 10;\n')
    write(repo, 'src/my calc.test.ts', 'import { test } from "vitest";\n')
    write(repo, '.gitignore', 'node_modules/\nreports/\n')
    if config:
        write(repo, 'stryker.config.json', config)
    if with_tool:
        write(repo, 'node_modules/@stryker-mutator/core/bin/stryker.js', '// stand-in\n')
    git(tmp_path, 'init', '-q', str(repo))
    commit(repo)
    write(repo, 'src/my calc.ts', 'export const a = 1;\nexport const big = (x: number) => x >= 10;\n')
    return repo


class FakeTools:
    """Replaces run_command: records the commands and writes a recorded report where the real tool would."""

    def __init__(self, code=0, output='', timeout=False, report=True, js_report=OWNED):
        self.calls, self.code, self.output, self.timeout, self.report = [], code, output, timeout, report
        self.js_report = js_report

    def __call__(self, command, cwd, env, timeout, capture, stop=None):
        if command[0] == sys.executable:  # the Python engine's own test runs are real
            return REAL_RUN_COMMAND(command, cwd, env, timeout, capture, stop)
        self.calls.append((list(command), Path(cwd), timeout))
        if command[:3] == ['dotnet', 'tool', 'restore']:
            return 0, ''
        if self.timeout:
            return None, ''
        if command[:2] == ['dotnet', 'stryker'] and self.report:
            out = Path(command[command.index('--output') + 1])
            work = out.parent.parent
            data = {**NET_FIXTURE, 'files': {str(work / 'Lib' / 'Calc.cs'): next(iter(NET_FIXTURE['files'].values()))}}
            (out / 'reports').mkdir(parents=True)
            (out / 'reports' / 'mutation-report.json').write_text(json.dumps(data), encoding='utf-8')
        elif command[0].endswith('node') or command[0] == 'node':
            if self.report:
                target = Path(cwd) / self.js_report
                target.parent.mkdir(parents=True, exist_ok=True)
                data = {**JS_FIXTURE, 'files': {'src/my calc.ts': next(iter(JS_FIXTURE['files'].values()))}}
                target.write_text(json.dumps(data), encoding='utf-8')
        return self.code, self.output


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """Run the CLI in-process in `repo`, with the tool runner replaced; return (exit code, stdout, stderr)."""
    monkeypatch.setattr(st.shutil, 'which', lambda name: name)
    work = tmp_path / 'wd'
    work.mkdir()

    def call(repo, fake, *args, base='HEAD'):
        monkeypatch.setattr(om, 'run_command', fake)
        monkeypatch.chdir(repo)
        before = tree_hash(repo)
        code = om.main(['--base', base, '--workdir', str(work), *args])
        assert tree_hash(repo) == before, 'the project changed'
        assert list(work.iterdir()) == [], 'a temp copy was left behind'
        return code
    return call


# ------------------------------------------------------------------------------------------------ counting

def to_rel(key):
    return key.replace('\\', '/').split('/copy/')[-1]


def test_dotnet_report_is_counted_and_filtered_mutants_are_dropped():
    report = st.parse_report(NET_FIXTURE, to_rel)
    # 7 mutants in the file: 2 Ignored by the mutate filter (dropped), 2 Killed, 1 Survived, 2 NoCoverage
    assert (report.mutants, report.killed, report.survived, report.timeout, report.other) == (5, 2, 3, 0, {})
    labels = [st.survivor_label(s) for s in report.survivors]
    assert labels[0] == 'Lib/Calc.cs:9 Equality mutation a > 10 -> a >= 10 (col 16)'
    assert [l.endswith('[no coverage]') for l in labels] == [False, True, True]


def test_js_report_is_counted():
    report = st.parse_report(JS_FIXTURE, lambda key: key)
    assert (report.mutants, report.killed, report.survived) == (2, 1, 1)
    assert st.survivor_label(report.survivors[0]) == 'calc.js:4 ArithmeticOperator a-b -> a + b (col 25)'


def test_unexpected_statuses_are_never_killed():
    def mutant(status, reason=None):
        return {'status': status, 'statusReason': reason, 'mutatorName': 'M', 'replacement': 'x',
                'location': {'start': {'line': 1, 'column': 1}, 'end': {'line': 1, 'column': 2}}}
    data = {'files': {'f.js': {'source': 'ab\n', 'mutants': [
        mutant('Killed'), mutant('Timeout'), mutant('Survived'), mutant('NoCoverage'), mutant('CompileError'),
        mutant('RuntimeError'), mutant('Ignored', 'static'), mutant('Ignored', 'Removed by mutate filter'),
        mutant('Pending'), mutant('SomethingNew')]}}}
    report = st.parse_report(data, lambda key: key)
    assert (report.killed, report.timeout, report.survived) == (2, 1, 2)  # timeout is inside killed
    assert report.mutants == 4
    assert report.other == {'CompileError': 1, 'RuntimeError': 1, 'Ignored': 1, 'Pending': 1, 'SomethingNew': 1}


def test_summary_line_matches_the_python_engine(capsys):
    report = st.parse_report(NET_FIXTURE, to_rel)
    report.other = {'CompileError': 2}
    st.print_report(report, 1.25, skipped_lines=7)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == 'mutants=5 killed=2 survived=3 timeout=0 seconds=1.2'  # the Python engine's exact shape
    assert len(lines) == 6 and 'CompileError=2' in lines[4] and '7 changed lines' in lines[5]


def test_empty_report_is_zero():
    report = st.parse_report({'files': {}}, lambda key: key)
    assert (report.mutants, report.killed, report.survived) == (0, 0, 0)


def test_report_paths_become_repo_relative(tmp_path):
    work = tmp_path / 'copy'
    (work / 'pkg').mkdir(parents=True)
    assert st.make_to_rel(work)(str(work / 'Lib' / 'Calc.cs')) == 'Lib/Calc.cs'
    assert st.make_to_rel(work, 'pkg')('src\\a.ts') == 'pkg/src/a.ts'
    assert st.make_to_rel(work)('src/a.ts') == 'src/a.ts'


def test_failure_classification():
    red = st.failure('ConfigError: There were failed tests in the initial test run.', 1)
    assert red.code == 1 and 'baseline is not green' in str(red)
    assert st.failure('Initial testrun has more than 50% failing tests.', 1).code == 1
    crash = st.failure('Unhandled exception: boom', 134)
    assert crash.code == 2 and 'boom' in str(crash)


# ------------------------------------------------------------------------------------------------ lines, cap, spans

def test_cap_is_round_robin_and_counts_the_skipped():
    taken, skipped = st.cap_lines({'a.js': {1, 2, 3, 4}, 'b.js': {10, 11}}, 3)
    assert taken == {'a.js': [1, 2], 'b.js': [10]} and skipped == 3
    assert st.cap_lines({'a.js': {1}}, 5) == ({'a.js': [1]}, 0)
    assert st.cap_lines({}, 5) == ({}, 0)


def test_ranges():
    assert st.to_ranges([9, 3, 4, 5]) == [(3, 5), (9, 9)]
    assert st.to_ranges([]) == []


def test_char_spans_count_utf16_units_and_crlf():
    text = 'ab\r\ncd\r\nef'
    assert st.char_spans(text, [(1, 1)]) == [(0, 2)]
    assert st.char_spans(text, [(2, 3)]) == [(4, 10)]  # last line has no newline
    assert st.char_spans('\U0001F600x\ny', [(2, 2)]) == [(4, 5)]  # the emoji is two UTF-16 units
    assert st.char_spans('a\nb', [(9, 9)]) == []


def test_budget_comes_from_max_mutants_and_per_line(cli, tmp_path):
    repo = make_js_repo(tmp_path)
    fake = FakeTools()
    assert cli(repo, fake, '--max-mutants', '4', '--per-line', '2') == 0
    command = fake.calls[-1][0]
    assert command[command.index('--mutate') + 1] == 'src/my calc.ts:2-2'


# ------------------------------------------------------------------------------------------------ selection

def test_select_drops_tests_deleted_only_and_non_matching():
    changed = {'Lib/Calc.cs': {3}, 'Tests/CalcTests.cs': {1}, 'Lib.Tests/Helper.cs': {1}, 'Lib/obj/x.cs': {1},
               'src/a.ts': None, 'src/a.test.ts': {1}, 'src/__tests__/b.ts': {1}, 'src/types.d.ts': {1},
               'vitest.config.ts': {1}, 'src/gone.js': set(), 'x.py': {1}, 'src/c.vue': {2}}
    chosen = st.select(changed)
    assert sorted(chosen['dotnet']) == ['Lib/Calc.cs']
    assert sorted(chosen['js']) == ['src/a.ts', 'src/c.vue']
    assert st.select({'x.py': {1}}) == {}
    assert st.select(changed, lambda rel: rel.endswith('.cs')) == {'dotnet': {'Lib/Calc.cs': {3}}}


def test_plan_dotnet_groups_by_test_project(tmp_path):
    repo = make_net_repo(tmp_path)
    files = om.tracked_files(repo)
    groups, problems = st.plan_dotnet(repo, files, {'Lib/Calc.cs': {1}})
    assert groups == {('Tests/Tests.csproj', 'Lib/Lib.csproj'): ['Lib/Calc.cs']} and problems == []
    groups, problems = st.plan_dotnet(repo, files, {'Tests/Other.cs': {1}, 'loose.cs': {1}})
    assert groups == {} and len(problems) == 1 and 'loose.cs' in problems[0]  # a test project's file is skipped


def test_plan_dotnet_needs_a_test_project(tmp_path):
    repo = tmp_path / 'r'
    write(repo, 'Lib/Lib.csproj', LIB_CSPROJ)
    write(repo, 'Lib/A.cs', 'class A {}\n')
    groups, problems = st.plan_dotnet(repo, ['Lib/Lib.csproj', 'Lib/A.cs'], {'Lib/A.cs': {1}})
    assert groups == {} and 'no test project references Lib/Lib.csproj' in problems[0]


def test_dotnet_patterns_and_glob_characters(tmp_path):
    write(tmp_path, 'Lib/Calc.cs', CALC)
    patterns = st.dotnet_patterns(tmp_path, 'Lib/Lib.csproj', {'Lib/Calc.cs': {7}})
    assert len(patterns) == 1 and patterns[0].startswith('**/Calc.cs{') and patterns[0].endswith('}')
    start, end = patterns[0][len('**/Calc.cs{'):-1].split('..')
    assert CALC[int(start):int(end)] == '        return a > 10;'


def test_find_manifest_walks_up(tmp_path):
    write(tmp_path, '.config/dotnet-tools.json', MANIFEST)
    (tmp_path / 'a' / 'b').mkdir(parents=True)
    assert st.find_manifest(tmp_path, tmp_path / 'a' / 'b') == tmp_path / '.config' / 'dotnet-tools.json'
    write(tmp_path, 'x/.config/dotnet-tools.json', '{"tools": {}}')
    assert st.find_manifest(tmp_path / 'x', tmp_path / 'x') is None


def test_js_helpers():
    assert st.detect_runner({'devDependencies': {'karma': '1', 'vitest': '1'}}) == 'vitest'
    assert st.detect_runner({'devDependencies': {'karma': '1'}}) == 'karma'
    assert st.detect_runner({}) is None
    assert st.js_mutate_arg({'a b.ts': {3, 4, 9}, 'c.js': {1}}) == 'a b.ts:3-4,a b.ts:9-9,c.js:1-1'
    assert st.js_mutate_arg({'new.js': set()}) == 'new.js'
    groups, problems = st.plan_js(['package.json', 'sub/package.json', 'sub/a.js', 'a.js', 'x/y.js'],
                                  {'sub/a.js': {1}, 'a.js': {1}})
    assert groups == {'sub': ['sub/a.js'], '': ['a.js']} and problems == []


# ------------------------------------------------------------------------------------------------ the CLI, fake tool

def test_dotnet_end_to_end_with_a_fake_tool(cli, tmp_path, capsys):
    repo = make_net_repo(tmp_path)
    fake = FakeTools()
    assert cli(repo, fake, '--jobs', '3') == 0
    out = capsys.readouterr().out
    assert 'orion-mutate: [csharp]' in out
    assert 'mutants=5 killed=2 survived=3 timeout=0 seconds=' in out
    assert 'Lib/Calc.cs:9 Equality mutation a > 10 -> a >= 10 (col 16)' in out
    restore, run = fake.calls
    assert restore[0] == ['dotnet', 'tool', 'restore'] and run[1].name == 'Tests'
    command = run[0]
    assert command[:4] == ['dotnet', 'stryker', '--project', 'Lib.csproj']
    assert command[command.index('--concurrency') + 1] == '3'
    pattern = command[command.index('--mutate') + 1]
    assert pattern.startswith('**/Calc.cs{') and 'Calc.cs{0..' not in pattern  # a span, not the whole file


def test_dotnet_tool_not_installed_says_how_to_install(cli, tmp_path, capsys):
    repo = make_net_repo(tmp_path, manifest=False)
    fake = FakeTools()
    assert cli(repo, fake) == 2
    err = capsys.readouterr().err
    assert 'dotnet new tool-manifest' in err and 'dotnet tool install dotnet-stryker' in err
    assert fake.calls == [], 'it must never install or run anything'


def test_missing_runtime_is_an_environment_problem(cli, tmp_path, capsys, monkeypatch):
    repo = make_net_repo(tmp_path)
    monkeypatch.setattr(st.shutil, 'which', lambda name: None)
    monkeypatch.setattr(om, 'run_command', FakeTools())
    monkeypatch.chdir(repo)
    assert om.main(['--base', 'HEAD', '--workdir', str(tmp_path)]) == 2
    assert 'not on PATH' in capsys.readouterr().err


def test_js_end_to_end_generates_a_config_and_links_node_modules(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    seen = {}

    class Spy(FakeTools):
        def __call__(self, command, cwd, env, timeout, capture, stop=None):
            seen['config'] = json.loads((Path(cwd) / '.orion-stryker.config.json').read_text())
            seen['linked'] = om.is_link(Path(cwd) / 'node_modules')
            return super().__call__(command, cwd, env, timeout, capture, stop)
    fake = Spy()
    assert cli(repo, fake) == 0
    out = capsys.readouterr().out
    assert 'orion-mutate: [javascript]' in out and 'mutants=2 killed=1 survived=1 timeout=0' in out
    command = fake.calls[-1][0]
    assert command[1].endswith('stryker.js') and command[2] == 'run'
    assert command[command.index('--mutate') + 1] == 'src/my calc.ts:2-2'  # the space stays inside one argument
    assert seen['config']['testRunner'] == 'vitest' and seen['linked'] is True
    assert command[-1].endswith('.orion-stryker.config.json')


def test_js_new_file_is_mutated_whole(cli, tmp_path):
    repo = make_js_repo(tmp_path)
    write(repo, 'src/new.js', 'export const x = 1 + 2;\n')
    fake = FakeTools()
    assert cli(repo, fake) == 0
    command = fake.calls[-1][0]
    assert 'src/new.js:1-2' in command[command.index('--mutate') + 1]


def test_js_tool_not_installed_says_how_to_install(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path, with_tool=False)
    fake = FakeTools()
    assert cli(repo, fake) == 2
    err = capsys.readouterr().err
    assert 'npm install --save-dev @stryker-mutator/core @stryker-mutator/vitest-runner' in err
    assert fake.calls == []


def test_karma_is_unsupported_with_a_clear_message(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path, package='{"devDependencies": {"karma": "6"}}')
    fake = FakeTools()
    assert cli(repo, fake) == 2
    err = capsys.readouterr().err
    assert 'Karma' in err and 'run Stryker manually' in err and fake.calls == []


def test_no_runner_and_no_config_is_a_note_not_an_error(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path, package='{"name": "p"}')
    assert cli(repo, FakeTools()) == 0
    assert 'names no supported test runner' in capsys.readouterr().out


def test_js_config_wrapper_requires_a_default_config_object():
    name, text = st.wrapper_config(Path('stryker.config.mjs'), 'vitest')
    assert name == '.orion-stryker.config.mjs'
    assert 'const user = loaded.default;' in text and '?? loaded' not in text
    assert 'stryker.config.mjs must export a default config object' in text


def test_own_stryker_config_is_wrapped(cli, tmp_path):
    repo = make_js_repo(tmp_path, config='{"testRunner": "vitest"}')
    fake = FakeTools()
    assert cli(repo, fake) == 0
    assert fake.calls[-1][0][-1].endswith('.orion-stryker.config.json')  # a wrapper that owns the report path


def test_red_baseline_is_exit_1(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    fake = FakeTools(code=1, output='ConfigError: There were failed tests in the initial test run.', report=False)
    assert cli(repo, fake) == 1
    assert 'baseline is not green' in capsys.readouterr().err


def test_crash_without_report_is_exit_2_with_the_tail(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    assert cli(repo, FakeTools(code=134, output='boom\nat somewhere', report=False)) == 2
    assert 'without a report' in capsys.readouterr().err


def test_hung_tool_is_killed_and_reported(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    fake = FakeTools(timeout=True)
    assert cli(repo, fake, '--engine-timeout', '7') == 2
    assert 'exceeded --engine-timeout (7 s)' in capsys.readouterr().err
    assert fake.calls[-1][2] == 7


def test_zero_exit_without_a_report_is_not_a_zero_count(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    assert cli(repo, FakeTools(report=False)) == 2
    captured = capsys.readouterr()
    assert 'wrote no mutation report at' in captured.err
    assert 'mutants=0' not in captured.out


def test_mixed_languages_run_each_engine_and_take_the_worst_exit(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    write(repo, 'calc.py', 'def f(x):\n    return x < 1\n')
    git(repo, 'add', 'calc.py')
    git(repo, 'commit', '-q', '-m', 'py')
    write(repo, 'calc.py', 'def f(x):\n    return x <= 1\n')
    write(repo, 'tests/test_calc.py', 'from calc import f\n\n\ndef test_f():\n    assert f(1)\n')
    json_out = tmp_path / 'both.json'
    code = cli(repo, FakeTools(), '--json', str(json_out), '--jobs', '1')
    captured = capsys.readouterr()
    out = captured.out
    assert code == 0, captured.err
    assert 'orion-mutate: [python]' in out and 'orion-mutate: [javascript]' in out
    assert out.count('mutants=') == 2
    data = json.loads(json_out.read_text())
    assert set(data['languages']) == {'python', 'javascript'} and data['mutants'] == sum(
        part['mutants'] for part in data['languages'].values())
    assert code == 0


def test_paths_filter_applies_to_every_engine(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    fake = FakeTools()
    assert cli(repo, fake, '--paths', 'nothing/*') == 0
    assert fake.calls == []
    assert 'no Python line changed' in capsys.readouterr().out


# ------------------------------------------------------------------------------------------------ real tools

def real_run(repo, tmp_path, *args):
    temp = tmp_path / 'real-tmp'
    temp.mkdir(exist_ok=True)
    env = dict(os.environ, TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp))
    done = subprocess.run([sys.executable, '-I', str(PLUGIN / 'hooks' / 'orion_mutate.py'), '--base', 'HEAD', *args],
                          cwd=repo, env=env, capture_output=True, text=True, timeout=900)
    assert [p.name for p in temp.iterdir() if p.name.startswith(om.WORK_PREFIX)] == [], 'a temp copy was left behind'
    return done


@pytest.mark.skipif(shutil.which('dotnet') is None, reason='dotnet is not installed')
def test_real_stryker_net(tmp_path):
    repo = tmp_path / 'net'
    write(repo, 'Lib/Lib.csproj', LIB_CSPROJ.replace('</PropertyGroup>', '<ImplicitUsings>enable</ImplicitUsings></PropertyGroup>'))
    write(repo, 'Lib/Calc.cs', 'namespace Lib;\npublic static class Calc\n{\n    public static bool IsBig(int a)\n    {\n'
                               '        return a > 10;\n    }\n}\n')
    write(repo, 'Tests/Tests.csproj', '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0'
                                      '</TargetFramework><ImplicitUsings>enable</ImplicitUsings></PropertyGroup>'
                                      '<ItemGroup><PackageReference Include="coverlet.collector" Version="6.0.4" />'
                                      '<PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.14.1" />'
                                      '<PackageReference Include="xunit" Version="2.9.3" />'
                                      '<PackageReference Include="xunit.runner.visualstudio" Version="3.1.4" />'
                                      '<ProjectReference Include="..\\Lib\\Lib.csproj" /></ItemGroup>'
                                      '<ItemGroup><Using Include="Xunit" /></ItemGroup></Project>')
    write(repo, 'Tests/CalcTests.cs', 'using Lib;\nnamespace Tests;\npublic class CalcTests\n{\n    [Fact] public void '
                                      'Weak() { Assert.False(Calc.IsBig(1)); }\n}\n')
    write(repo, '.config/dotnet-tools.json', MANIFEST)
    write(repo, '.gitignore', 'bin/\nobj/\nStrykerOutput/\n')
    git(tmp_path, 'init', '-q', str(repo))
    commit(repo)
    restored = subprocess.run(['dotnet', 'tool', 'restore'], cwd=repo, capture_output=True, text=True)
    if restored.returncode != 0:
        pytest.skip('Stryker.NET cannot be restored here (offline NuGet?)')
    shutil.rmtree(repo / 'obj', ignore_errors=True)
    write(repo, 'Lib/Calc.cs', (repo / 'Lib/Calc.cs').read_text().replace('a > 10', 'a >= 10'))
    before = tree_hash(repo)
    done = real_run(repo, tmp_path, '--jobs', '2')
    assert done.returncode == 0, done.stderr + done.stdout
    line = next(l for l in done.stdout.splitlines() if l.startswith('mutants='))
    values = dict(part.split('=') for part in line.split())
    assert int(values['survived']) >= 1 and int(values['mutants']) >= 1
    assert 'Lib/Calc.cs:6 ' in done.stdout
    assert tree_hash(repo) == before


@pytest.mark.skipif(shutil.which('node') is None or not os.environ.get('ORION_STRYKER_JS_MODULES'),
                    reason='node, or a node_modules with StrykerJS + vitest (ORION_STRYKER_JS_MODULES), is missing')
def test_real_stryker_js(tmp_path):
    modules = Path(os.environ['ORION_STRYKER_JS_MODULES'])
    repo = tmp_path / 'js'
    write(repo, 'package.json', '{"name":"p","private":true,"type":"module","devDependencies":{"vitest":"*"}}')
    write(repo, 'calc.js', 'export const add = (a, b) => a + b;\nexport const isBig = (a) => a > 10;\n')
    write(repo, 'calc.test.js', "import { test, expect } from 'vitest';\nimport { add, isBig } from './calc.js';\n"
                                "test('add', () => { expect(add(2, 3)).toBe(5); });\n"
                                "test('weak', () => { expect(isBig(1)).toBe(false); });\n")
    write(repo, '.gitignore', 'node_modules/\nreports/\n.stryker-tmp/\n')
    git(tmp_path, 'init', '-q', str(repo))
    commit(repo)
    make_junction(repo / 'node_modules', modules)
    write(repo, 'calc.js', 'export const add = (a, b) => a + b;\nexport const isBig = (a) => a >= 10;\n')
    before = tree_hash(repo)
    done = real_run(repo, tmp_path, '--jobs', '2')
    assert done.returncode == 0, done.stderr + done.stdout
    values = dict(part.split('=') for part in next(l for l in done.stdout.splitlines() if l.startswith('mutants=')).split())
    assert int(values['survived']) >= 1 and 'calc.js:2 ' in done.stdout
    assert tree_hash(repo) == before
    assert not (repo / '.stryker-tmp').exists() and not (repo / 'reports').exists()


def make_junction(link, target):
    if os.name == 'nt':
        done = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(target)], capture_output=True)
        if done.returncode != 0:
            pytest.skip('cannot create a junction here')
    else:
        os.symlink(target, link, target_is_directory=True)


# ------------------------------------------------------------------------------------------------ boundaries (from the mutants)

def test_boundaries():
    assert st.utf16_len('\uffff') == 1 and st.utf16_len('\U00010000') == 2
    assert st.snippet('x' * 60) == 'x' * 60 and st.snippet('x' * 61) == 'x' * 57 + '...'
    assert st.json_config(None) == {}


def test_single_test_project_is_the_fallback_but_two_are_not(tmp_path):
    for name in ('A', 'B'):
        write(tmp_path, f'{name}.Tests/{name}.Tests.csproj', TESTS_CSPROJ.replace(r'..\Lib\Lib.csproj', 'nothing.csproj'))
    write(tmp_path, 'Lib/Lib.csproj', LIB_CSPROJ)
    files = ['Lib/Lib.csproj', 'Lib/A.cs', 'A.Tests/A.Tests.csproj', 'B.Tests/B.Tests.csproj']
    assert st.plan_dotnet(tmp_path, files, {'Lib/A.cs': {1}})[0] == {}
    groups, _ = st.plan_dotnet(tmp_path, [f for f in files if 'B.Tests' not in f], {'Lib/A.cs': {1}})
    assert list(groups) == [('A.Tests/A.Tests.csproj', 'Lib/Lib.csproj')]


def test_stryker_js_is_found_in_a_parent_folder_and_not_above_the_repo(tmp_path):
    write(tmp_path, 'repo/node_modules/@stryker-mutator/core/bin/stryker.js', '//\n')
    assert st.find_stryker_js(tmp_path / 'repo', 'pkg/sub') == tmp_path / 'repo' / Path(*st.STRYKER_JS_BIN)
    write(tmp_path, 'node_modules/@stryker-mutator/core/bin/stryker.js', '//\n')
    assert st.find_stryker_js(tmp_path / 'other', '') is None


def test_json_config_only_reads_json(tmp_path):
    write(tmp_path, 'stryker.config.json', '{"testRunner": "jest"}')
    write(tmp_path, 'stryker.config.mjs', 'export default {testRunner: "jest"};')
    assert st.json_config(tmp_path / 'stryker.config.json') == {'testRunner': 'jest'}
    assert st.json_config(tmp_path / 'stryker.config.mjs') == {}


def test_unverified_runner_is_said(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path, package='{"devDependencies": {"jest": "30"}}')
    assert cli(repo, FakeTools()) == 0
    assert 'jest runner is not verified' in capsys.readouterr().out


def test_dotnet_no_report_is_exit_2_whatever_the_tool_exit_code(cli, tmp_path, capsys):
    repo = make_net_repo(tmp_path)
    assert cli(repo, FakeTools(report=False)) == 2
    assert 'wrote no mutation report' in capsys.readouterr().err
    assert cli(repo, FakeTools(code=1, output='boom', report=False)) == 2
    assert 'without a report' in capsys.readouterr().err


def test_workdir_setting_and_bad_values(tmp_path, monkeypatch, capsys):
    repo = make_js_repo(tmp_path)
    own = tmp_path / 'own wd'
    own.mkdir()
    write(repo, '.claude/orion.json', json.dumps({'mutate_workdir': str(own)}))
    monkeypatch.setattr(st.shutil, 'which', lambda name: name)
    fake = FakeTools()
    monkeypatch.setattr(om, 'run_command', fake)
    monkeypatch.chdir(repo)
    assert om.main(['--base', 'HEAD']) == 0
    assert fake.calls[-1][1].parent == own
    write(repo, '.claude/orion.json', json.dumps({'mutate_workdir': 5}))
    assert om.main(['--base', 'HEAD']) == 2
    assert 'must be a string' in capsys.readouterr().err
    assert om.main(['--base', 'HEAD', '--engine-timeout', '0']) == 2


def test_javascript_only_change_does_not_run_python(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    assert cli(repo, FakeTools()) == 0
    out = capsys.readouterr().out
    assert '[python]' not in out and 'no Python line' not in out


# ------------------------------------------------------------------------------------------------ round 1 fixes

def run_cli(repo, tmp_path, *args, merge=False):
    temp = tmp_path / 'cli-tmp'
    temp.mkdir(exist_ok=True)
    env = dict(os.environ, TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp))
    extra = {'stderr': subprocess.STDOUT} if merge else {}
    return subprocess.run([sys.executable, '-I', str(PLUGIN / 'hooks' / 'orion_mutate.py'), '--base', 'HEAD', *args],
                          cwd=repo, env=env, capture_output=not merge, stdout=subprocess.PIPE if merge else None,
                          text=True, timeout=300, **extra)


def make_py_repo(tmp_path, extra, name='py'):
    """A Python project with a changed line, plus `extra` {path: (before, after)} files of another language."""
    repo = tmp_path / name
    write(repo, 'app.py', 'def big(a):\n    return a > 10\n')
    write(repo, 'tests/test_app.py', 'from app import big\n\n\ndef test_big():\n    assert big(11) and not big(10)\n')
    for rel, (before, _) in extra.items():
        write(repo, rel, before)
    git(tmp_path, 'init', '-q', str(repo))
    commit(repo)
    write(repo, 'app.py', 'def big(a):\n    return a >= 11\n')
    for rel, (_, after) in extra.items():
        write(repo, rel, after)
    return repo


def summary_of(out):
    line = next(l for l in out.splitlines() if l.startswith('mutants='))
    return dict(part.split('=') for part in line.split())


STRAY_CASES = [
    {'static/site.js': ('function go(a){ return a > 1; }\n', 'function go(a){ return a >= 2; }\n')},
    {'tools/gen.cs': ('class X { static bool B(int a) => a > 1; }\n', 'class X { static bool B(int a) => a >= 2; }\n')},
    {'web/package.json': ('{"name": "w"}', '{"name": "w2"}'), 'web/a.js': ('x = a > 1;\n', 'x = a >= 2;\n')},
    {'lib/Lib.csproj': (LIB_CSPROJ, LIB_CSPROJ + '\n'),
     'lib/A.cs': ('class A { bool B(int a) => a > 1; }\n', 'class A { bool B(int a) => a >= 2; }\n')},
]


@pytest.mark.parametrize('extra', STRAY_CASES, ids=['js-no-package', 'cs-no-project', 'package-no-runner',
                                                    'cs-project-no-test-project'])
def test_file_of_another_language_outside_a_mutable_project_never_changes_the_exit(tmp_path, extra):
    repo = make_py_repo(tmp_path, extra)
    done = run_cli(repo, tmp_path, '--jobs', '1')
    assert done.returncode == 0, 'STRAY FILE BROKE PYTHON EXIT: ' + done.stderr
    assert 'language not supported' in done.stdout and 'not mutated' in done.stdout
    assert summary_of(done.stdout)['mutants'] != '0'  # the Python summary is still there


def test_missing_runtimes_do_not_matter_when_only_stray_files_changed(tmp_path, monkeypatch, capsys):
    repo = make_py_repo(tmp_path, {'static/site.js': ('a > 1;\n', 'a >= 2;\n'), 'tools/gen.cs': ('a > 1;\n', 'a >= 2;\n')})
    monkeypatch.setattr(st.shutil, 'which', lambda name: None)
    monkeypatch.chdir(repo)
    assert om.main(['--base', 'HEAD', '--workdir', str(tmp_path), '--jobs', '1']) == 0, 'NODE MISSING BROKE PYTHON EXIT'
    assert 'mutants=' in capsys.readouterr().out


def test_moved_report_of_a_js_config_is_counted_not_zero(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    write(repo, 'stryker.config.mjs', "export default { testRunner: 'vitest', jsonReporter: { fileName: 'out/m.json' } };\n")
    seen = {}

    class Spy(FakeTools):
        def __call__(self, command, cwd, env, timeout, capture, stop=None):
            seen['wrapper'] = Path(command[-1]).read_text()
            return super().__call__(command, cwd, env, timeout, capture, stop)
    code = cli(repo, Spy())
    out = capsys.readouterr().out
    assert code == 0 and 'mutants=2 killed=1 survived=1' in out, 'SILENT ZERO: ' + out
    assert './stryker.config.mjs' in seen['wrapper'] and OWNED in seen['wrapper']


def test_glob_characters_in_a_path_are_noted_and_counted_as_skipped(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    write(repo, 'src/[id].js', 'export const a = 1 + 2;\n')
    fake = FakeTools()
    assert cli(repo, fake) == 0
    out = capsys.readouterr().out
    assert 'src/[id].js' in out and 'not mutated' in out and 'changed lines were not passed' in out
    command = fake.calls[-1][0]
    assert '[id]' not in command[command.index('--mutate') + 1]


def test_glob_characters_in_a_csharp_path_are_noted(tmp_path, capsys):
    repo = make_net_repo(tmp_path)
    write(repo, 'Lib/a,b.cs', 'class A {}\n')
    plan = st.plan_engine('dotnet', repo, om.tracked_files(repo), {'Lib/a,b.cs': None, 'Lib/Calc.cs': {7}})
    assert list(plan['selected']) == ['Lib/Calc.cs'] and plan['skipped'] == 2
    assert 'Lib/a,b.cs' in capsys.readouterr().out


def test_first_error_line_survives_a_long_stack():
    output = 'ConfigError: bad glob\n' + '\n'.join(f'    at frame{i}' for i in range(40))
    assert 'ConfigError: bad glob' in str(st.failure(output, 1))


def test_test_folder_names_do_not_match_latest_or_contest():
    assert not st.is_cs_test_path('Latest/Calc.cs') and not st.is_cs_test_path('Contest/A.cs')
    assert st.is_cs_test_path('UnitTests/A.cs') and st.is_cs_test_path('Lib.Tests/A.cs') and st.is_cs_test_path('tests/A.cs')


def test_problems_and_headers_keep_their_order_when_piped(tmp_path):
    repo = make_js_repo(tmp_path, with_tool=False)
    done = run_cli(repo, tmp_path, merge=True)
    lines = done.stdout.splitlines()
    assert done.returncode == 2
    assert lines.index('orion-mutate: [javascript]') < next(i for i, l in enumerate(lines) if 'npm install' in l)


def test_combined_json_keeps_skipped_and_not_counted(cli, tmp_path):
    repo = make_js_repo(tmp_path)
    write(repo, 'src/[id].js', 'export const a = 1 + 2;\n')
    write(repo, 'calc.py', 'def f(x):\n    return x < 1\n')
    git(repo, 'add', 'calc.py')
    git(repo, 'commit', '-q', '-m', 'py')
    write(repo, 'calc.py', 'def f(x):\n    return x <= 1\n')
    write(repo, 'tests/test_calc.py', 'from calc import f\n\n\ndef test_f():\n    assert f(1)\n')
    out = tmp_path / 'c.json'
    assert cli(repo, FakeTools(), '--json', str(out), '--jobs', '1') == 0
    data = json.loads(out.read_text())
    assert data['skipped_lines'] >= 1 and 'not_counted' in data


def test_a_committed_old_report_is_never_picked_when_the_owned_report_is_missing(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    write(repo, 'stryker.config.mjs', "export default { testRunner: 'vitest', jsonReporter: { fileName: 'out/m.json' } };\n")
    stale = {**JS_FIXTURE, 'files': {'src/my calc.ts': {**next(iter(JS_FIXTURE['files'].values())),
             'mutants': [{**m, 'status': 'Killed'} for m in next(iter(JS_FIXTURE['files'].values()))['mutants']] * 20}}}
    write(repo, 'fixtures/old-report.json', json.dumps(stale))
    git(repo, 'add', 'fixtures')
    git(repo, 'commit', '-q', '-m', 'sample')
    code = cli(repo, FakeTools(js_report='out/m.json'))  # the tool wrote somewhere else than the owned path
    captured = capsys.readouterr()
    assert 'mutants=40' not in captured.out, 'STALE REPORT USED: ' + captured.out
    assert code == 2 and 'mutation.json' in captured.err and 'wrote no mutation report' in captured.err


def test_a_report_left_at_the_owned_path_by_a_committed_file_is_removed_before_the_run(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    write(repo, OWNED, json.dumps(JS_FIXTURE))
    git(repo, 'add', '-f', OWNED)
    git(repo, 'commit', '-q', '-m', 'old report')
    assert cli(repo, FakeTools(report=False)) == 2
    assert 'wrote no mutation report' in capsys.readouterr().err


def test_dotnet_stale_report_in_the_output_folder_is_not_used(cli, tmp_path, capsys):
    repo = make_net_repo(tmp_path)
    write(repo, '.orion-stryker-out/net0/reports/mutation-report.json', json.dumps(NET_FIXTURE))
    git(repo, 'add', '-f', '.orion-stryker-out')
    git(repo, 'commit', '-q', '-m', 'old report')
    assert cli(repo, FakeTools(report=False)) == 2
    assert 'wrote no mutation report' in capsys.readouterr().err


@pytest.mark.parametrize('name, text, expect', [
    ('stryker.config.json', '{"testRunner": "vitest", "jsonReporter": {"fileName": "x/y.json", "other": 1}}', None),
    ('stryker.config.cjs', "module.exports = { testRunner: 'vitest' };\n", './stryker.config.cjs'),
    ('.stryker.conf.js', "export default { testRunner: 'vitest' };\n",'./.stryker.conf.js'),
])
def test_wrapper_config_keeps_the_user_config_and_owns_the_report(tmp_path, name, text, expect):
    write(tmp_path, name, text)
    out_name, out_text = st.wrapper_config(tmp_path / name, 'vitest')
    if expect is None:
        data = json.loads(out_text)
        assert out_name == '.orion-stryker.config.json' and data['testRunner'] == 'vitest'
        assert data['jsonReporter'] == {'fileName': OWNED, 'other': 1}
    else:
        assert out_name == '.orion-stryker.config.mjs' and expect in out_text and OWNED in out_text


def test_unreadable_json_config_is_exit_2_not_a_silent_default(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path, config='{"testRunner": ')
    fake = FakeTools()
    assert cli(repo, fake) == 2
    assert 'cannot be read as JSON' in capsys.readouterr().err and fake.calls == []


def test_glob_name_of_a_supported_file_is_not_called_unsupported_and_is_counted_when_no_engine_runs(cli, tmp_path, capsys):
    repo = make_js_repo(tmp_path)
    git(repo, 'checkout', '-q', '--', 'src')  # only the glob-named file changes
    write(repo, 'src/[id].js', 'export const a = 1 + 2;\n')
    fake = FakeTools()
    out_json = tmp_path / 'g.json'
    assert cli(repo, fake, '--json', str(out_json)) == 0
    out = capsys.readouterr().out
    assert 'not mutated: src/[id].js (' in out and 'language not supported' not in out, 'WRONG NOTE: ' + out
    assert re.search(r'\d+ changed lines were not mutated', out) and fake.calls == []
    assert json.loads(out_json.read_text())['skipped_by_cap'] >= 1, 'DROPPED LINES NOT COUNTED'


def test_the_owned_report_path_is_the_one_the_tests_assume():
    assert st.OWNED_JS_REPORT == OWNED
