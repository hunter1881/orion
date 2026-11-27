"""orion-mutate engines for C# (Stryker.NET) and JavaScript/TypeScript (StrykerJS).

Used by orion_mutate.py (standard library only). It prints the same summary line as the Python engine,
`mutants=N killed=K survived=S timeout=T seconds=X`, then one line per survivor, and returns the same exit codes
(0 finished, 1 red baseline, 2 invalid use or environment problem).

How a run goes (the project is never written):
  1. the changed lines come from git (`git diff -U0`, done by orion_mutate.py); test files are dropped;
  2. the project is copied once to a disposable folder (links are not followed); `node_modules` folders are linked
     into the copy, never copied;
  3. the tool runs in the copy, only on the changed lines (see "Cap"), with its JSON report in the copy;
  4. the report is read and counted.

Counting (statuses of the mutation-testing-elements JSON schema, same for both tools):
  killed   = Killed + Timeout (a mutant that hangs the tests is detected, as in the Python engine)
  survived = Survived + NoCoverage (no test runs that code: for our purpose it is a survivor; its line says so)
  not counted, reported on one extra line: CompileError, RuntimeError, Ignored and any other status. None of them was
  killed by a test, so they never raise `killed`; `mutants` is killed + survived.
  .NET mutants that Stryker ignored only because they lie outside the requested lines are dropped silently.

Cap: neither tool has a max-mutants option. The cap is applied to the input: ceil(max_mutants / per_line) changed
lines are passed per language (taken round-robin over the files), the rest is printed as skipped. A line can
yield more than per_line mutants, so the total can be higher than --max-mutants. A wall-clock limit
(--engine-timeout) kills the tool and its whole process tree.
"""
import json
import math
import os
import posixpath
import re
import shutil
import sys
import time
from pathlib import Path

CS_SUFFIXES = {'.cs'}
JS_SUFFIXES = {'.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.vue'}
HANDLED_SUFFIXES = CS_SUFFIXES | JS_SUFFIXES
DEFAULT_ENGINE_TIMEOUT_S = 1800
SNIPPET_MAX = 60
JS_TEST_DIRS = {'tests', 'test', '__tests__', '__mocks__', 'e2e', 'cypress', 'node_modules', 'dist', 'build', 'coverage'}
CS_SKIP_DIRS = {'bin', 'obj'}
CS_SKIP_NAMES = re.compile(r'(\.Designer|\.g|\.generated)\.cs$|^(AssemblyInfo|GlobalUsings)\.cs$', re.I)
CS_TEST_DIR = re.compile(r'(^|[._-])[Tt]ests?$|[a-z0-9]Tests?$')  # tests, Lib.Tests, UnitTests; not Latest, Contest
CS_TEST_PROJECT = re.compile(r'Microsoft\.NET\.Test\.Sdk|<IsTestProject>\s*true|MSTest\.TestFramework|xunit\.v3|'
                             r'Microsoft\.Testing\.Platform', re.I)
STRYKER_CONFIG_NAMES = [f'{p}stryker{s}.{e}' for p in ('', '.') for s in ('.conf', '.config')
                        for e in ('json', 'js', 'mjs', 'cjs')]
STRYKER_JS_BIN = ('node_modules', '@stryker-mutator', 'core', 'bin', 'stryker.js')
JS_RUNNERS = ('vitest', 'jest', 'mocha', 'jasmine', 'karma')  # detection order
VERIFIED_RUNNERS = {'vitest'}
OWNED_JS_REPORT = '.orion-stryker-out/mutation.json'  # where the wrapper config sends the report (relative to the run folder)
INSTALL_DOTNET = ('Stryker.NET is not installed for this project. Install it as a LOCAL tool (never globally): in '
                  'the repository root run `dotnet new tool-manifest` then `dotnet tool install dotnet-stryker`, and '
                  'commit .config/dotnet-tools.json.')
INSTALL_JS = ('StrykerJS is not installed in {pkg}. Add it as a devDependency: `npm install --save-dev '
              '@stryker-mutator/core @stryker-mutator/{runner}-runner` (orion-mutate never installs it).')
GLOB_CHARS = re.compile(r'[{}\[\]*?!(),]')  # would change a --mutate pattern or split the list
INITIAL_RUN_FAILED = re.compile(r'initial test ?run|failed tests in the initial', re.I)


class EngineError(Exception):
    """A problem with a stated exit code: 1 red baseline, 2 environment or invalid use."""

    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------------------------- selection

def is_cs_test_path(rel):
    parts = rel.split('/')
    name = parts[-1]
    return (any(p in CS_SKIP_DIRS for p in parts[:-1]) or bool(CS_SKIP_NAMES.search(name))
            or name.endswith(('Tests.cs', 'Test.cs')) or any(CS_TEST_DIR.search(p) for p in parts[:-1]))


def is_js_test_path(rel):
    parts = rel.split('/')
    name = parts[-1]
    return (any(p in JS_TEST_DIRS for p in parts[:-1]) or bool(re.search(r'\.(test|spec)\.[^.]+$', name))
            or name.endswith('.d.ts') or bool(re.search(r'\.config\.[cm]?[jt]s$', name))
            or bool(re.match(r'\.?stryker\.', name)))


def select(changed, matches=None):
    """Split the changed files by engine: {'dotnet': {rel: lines}, 'js': {rel: lines}}, tests dropped, empty
    engines omitted. `matches` is an optional predicate for --paths."""
    chosen = {'dotnet': {}, 'js': {}}
    for rel, lines in changed.items():
        suffix = posixpath.splitext(rel)[1]
        if lines is not None and not lines:
            continue  # only deleted lines
        if matches and not matches(rel):
            continue
        if suffix in CS_SUFFIXES and not is_cs_test_path(rel):
            chosen['dotnet'][rel] = lines
        elif suffix in JS_SUFFIXES and not is_js_test_path(rel):
            chosen['js'][rel] = lines
    return {name: files for name, files in chosen.items() if files}


# ---------------------------------------------------------------------------------------------- lines and cap

def cap_lines(per_file, budget):
    """Take at most `budget` lines, one per file in turn (round-robin), so no file starves the others.
    Return ({rel: sorted lines}, number of lines skipped)."""
    queues = {rel: sorted(lines) for rel, lines in sorted(per_file.items())}
    total = sum(len(v) for v in queues.values())
    taken = {rel: [] for rel in queues}
    left = budget
    while left > 0 and any(queues.values()):
        for rel, queue in queues.items():
            if queue and left > 0:
                taken[rel].append(queue.pop(0))
                left -= 1
    taken = {rel: sorted(v) for rel, v in taken.items() if v}
    return taken, total - sum(len(v) for v in taken.values())


def to_ranges(lines):
    """[3, 4, 5, 9] -> [(3, 5), (9, 9)]"""
    ranges = []
    for line in sorted(lines):
        if ranges and line == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], line)
        else:
            ranges.append((line, line))
    return ranges


def utf16_len(text):
    return len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)


def char_spans(text, ranges):
    """Stryker.NET spans are character offsets: (first line start, last line end without its newline) in UTF-16
    units, as .NET counts them. `text` keeps its original line endings (a CR stays at the end of its line)."""
    lines = text.split('\n')
    starts, position = [], 0
    for line in lines:
        starts.append(position)
        position += utf16_len(line) + 1
    spans = []
    for first, last in ranges:
        if first > len(lines):
            continue
        last = min(last, len(lines))
        end = starts[last - 1] + utf16_len(lines[last - 1].rstrip('\r'))
        spans.append((starts[first - 1], end))
    return spans


def read_text(path):
    return path.read_bytes().decode('utf-8-sig', 'replace')


def lines_of(root, rel, lines):
    """The changed lines; a whole-new file (None) means every line of it."""
    if lines is not None:
        return set(lines)
    try:
        return set(range(1, read_text(root / rel).count('\n') + 2))
    except OSError:
        return set()


# ---------------------------------------------------------------------------------------------- report

class Report:
    def __init__(self):
        self.killed = self.survived = self.timeout = 0
        self.other = {}
        self.survivors = []  # (rel, line, column, operator, before, after, no_coverage)

    @property
    def mutants(self):
        return self.killed + self.survived

    def merge(self, other):
        self.killed += other.killed
        self.survived += other.survived
        self.timeout += other.timeout
        for status, count in other.other.items():
            self.other[status] = self.other.get(status, 0) + count
        self.survivors.extend(other.survivors)


def snippet(text):
    text = ' '.join(text.split())
    return text if len(text) <= SNIPPET_MAX else text[:SNIPPET_MAX - 3] + '...'


def original_text(source, location):
    """The source text a mutant replaces; locations are 1-based lines and columns, the end column is exclusive."""
    try:
        lines = source.split('\n')
        (sl, sc), (el, ec) = ((location['start']['line'], location['start']['column']),
                              (location['end']['line'], location['end']['column']))
        if sl == el:
            return lines[sl - 1][sc - 1:ec - 1]
        parts = [lines[sl - 1][sc - 1:], *lines[sl:el - 1], lines[el - 1][:ec - 1]]
        return '\n'.join(parts)
    except (KeyError, IndexError, TypeError):
        return ''


def parse_report(data, to_rel):
    """Count a mutation-testing-elements report. `to_rel` turns the report's file key into the repo-relative path."""
    report = Report()
    for key, entry in (data.get('files') or {}).items():
        rel = to_rel(key)
        source = entry.get('source') or ''
        for mutant in entry.get('mutants') or []:
            status = str(mutant.get('status'))
            reason = str(mutant.get('statusReason') or '')
            if status == 'Ignored' and 'mutate filter' in reason:
                continue  # outside the requested lines: never a candidate
            if status in ('Killed', 'Timeout'):
                report.killed += 1
                report.timeout += status == 'Timeout'
            elif status in ('Survived', 'NoCoverage'):
                report.survived += 1
                where = mutant.get('location') or {}
                start = where.get('start') or {}
                report.survivors.append((rel, start.get('line', 0), start.get('column', 0),
                                         str(mutant.get('mutatorName', '?')), original_text(source, where),
                                         str(mutant.get('replacement', '')), status == 'NoCoverage'))
            else:
                report.other[status] = report.other.get(status, 0) + 1
    report.survivors.sort(key=lambda s: s[:3])
    return report


def survivor_label(survivor):
    rel, line, column, operator, before, after, no_coverage = survivor
    return (f'{rel}:{line} {operator} {snippet(before)} -> {snippet(after)} (col {column})'
            + (' [no coverage]' if no_coverage else ''))


def print_report(report, seconds, skipped_lines=0):
    print(f'mutants={report.mutants} killed={report.killed} survived={report.survived} timeout={report.timeout} '
          f'seconds={seconds:.1f}')
    for survivor in report.survivors:
        print(survivor_label(survivor))
    if report.other:
        counted = ' '.join(f'{name}={count}' for name, count in sorted(report.other.items()))
        print(f'orion-mutate: not counted (not killed by a test, not a survivor): {counted}')
    if skipped_lines:
        print(f'orion-mutate: capped, {skipped_lines} changed lines were not passed to the tool; '
              '--max-mutants N runs more (in a review, only when the orchestrator asks).')


def report_data(report, seconds, skipped_lines=0):
    return {'mutants': report.mutants, 'killed': report.killed, 'survived': report.survived,
            'timeout': report.timeout, 'seconds': round(seconds, 1), 'skipped_lines': skipped_lines,
            'not_counted': dict(report.other),
            'details': [{'file': s[0], 'line': s[1], 'column': s[2], 'operator': s[3], 'before': snippet(s[4]),
                         'after': snippet(s[5]), 'status': 'no_coverage' if s[6] else 'survived'}
                        for s in report.survivors]}


# ---------------------------------------------------------------------------------------------- C# planning

def owner_project(csprojs, rel):
    """The nearest project file at or above the file's folder, or None."""
    folder = posixpath.dirname(rel)
    while True:
        found = sorted(p for p in csprojs if posixpath.dirname(p) == folder)
        if found:
            return found[0]
        if not folder:
            return None
        folder = posixpath.dirname(folder)


def test_projects(root, csprojs):
    """{test project: set of the project files it references directly}."""
    found = {}
    for proj in csprojs:
        try:
            text = read_text(root / proj)
        except OSError:
            continue
        if not CS_TEST_PROJECT.search(text):
            continue
        refs = set()
        for ref in re.findall(r'<ProjectReference\s+[^>]*Include="([^"]+)"', text, re.I):
            refs.add(posixpath.normpath(posixpath.join(posixpath.dirname(proj), ref.replace('\\', '/'))))
        found[proj] = refs
    return found


def plan_dotnet(root, files, selected):
    """Group the changed C# files by (test project, project to mutate).
    Return ({(test_project, project): [rel, ...]}, [problem messages])."""
    csprojs = [f for f in files if f.endswith('.csproj')]
    tests = test_projects(root, csprojs)
    groups, problems = {}, []
    for rel in sorted(selected):
        proj = owner_project(csprojs, rel)
        if proj is None:
            problems.append(f'{rel}: no .csproj above it; Stryker.NET needs the project that holds the file.')
            continue
        if proj in tests:
            continue  # the file belongs to a test project: tests are not mutated
        refs = sorted(t for t, r in tests.items() if proj in r)
        if not refs and len(tests) == 1:
            refs = list(tests)
        if not refs:
            problems.append(f'{rel}: no test project references {proj}; Stryker.NET mutates a project through a '
                            'separate test project.')
            continue
        groups.setdefault((refs[0], proj), []).append(rel)
    return groups, problems


def find_manifest(root, start):
    """The local tool manifest that lists dotnet-stryker, walking up from `start` (a folder) to the repo root."""
    folder = Path(start)
    while True:
        for candidate in (folder / '.config' / 'dotnet-tools.json', folder / 'dotnet-tools.json'):
            try:
                tools = json.loads(candidate.read_text(encoding='utf-8-sig')).get('tools', {})
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(tools, dict) and 'dotnet-stryker' in tools:
                return candidate
        if folder == root or folder.parent == folder:
            return None
        folder = folder.parent


def dotnet_command(project_file, patterns, out_dir, jobs):
    command = ['dotnet', 'stryker', '--project', project_file, '-r', 'json', '--output', str(out_dir),
               '--concurrency', str(jobs)]
    for pattern in patterns:
        command += ['--mutate', pattern]
    return command


def dotnet_patterns(root, proj, rel_lines):
    """`**/<path from the project folder>{a..b}` per range, or the whole file when no range is known."""
    folder = posixpath.dirname(proj)
    patterns = []
    for rel, lines in sorted(rel_lines.items()):
        inner = posixpath.relpath(rel, folder or '.')
        spans = char_spans(read_text(root / rel), to_ranges(lines))
        patterns += [f'**/{inner}{{{a}..{b}}}' for a, b in spans] or [f'**/{inner}']
    return patterns


# ---------------------------------------------------------------------------------------------- JS planning

def package_dir(package_dirs, rel):
    """The nearest folder at or above the file that holds a package.json ('' is the repo root), or None."""
    folder = posixpath.dirname(rel)
    while True:
        if folder in package_dirs:
            return folder
        if not folder:
            return None
        folder = posixpath.dirname(folder)


def plan_js(files, selected):
    """Group the changed JS/TS files by package folder. Return ({folder: [rel, ...]}, [problems])."""
    package_dirs = {posixpath.dirname(f) for f in files if posixpath.basename(f) == 'package.json'}
    groups, problems = {}, []
    for rel in sorted(selected):
        folder = package_dir(package_dirs, rel)
        if folder is None:
            problems.append(f'{rel}: no package.json above it; StrykerJS runs from the package folder.')
        else:
            groups.setdefault(folder, []).append(rel)
    return groups, problems


def read_package(path):
    try:
        data = json.loads(read_text(path))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def detect_runner(package):
    """The first known test runner among the package's dependencies, or None."""
    deps = {**(package.get('dependencies') or {}), **(package.get('devDependencies') or {})}
    return next((name for name in JS_RUNNERS if name in deps), None)


def find_stryker_js(root, folder):
    """Path of stryker.js in node_modules at or above the package folder (inside the repo), or None."""
    current = root / folder if folder else root
    while True:
        candidate = current.joinpath(*STRYKER_JS_BIN)
        if candidate.is_file():
            return candidate
        if current == root or current.parent == current:
            return None
        current = current.parent


def existing_config(path):
    return next((path / name for name in STRYKER_CONFIG_NAMES if (path / name).is_file()), None)


def json_config(config):
    if config is None or config.suffix != '.json':
        return {}
    try:
        data = json.loads(read_text(config))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def generated_config(runner):
    return {'testRunner': runner, 'plugins': [f'@stryker-mutator/{runner}-runner'], 'coverageAnalysis': 'perTest',
            'reporters': ['json'], 'jsonReporter': {'fileName': OWNED_JS_REPORT}}


def wrapper_config(config, runner):
    """(file name, text) of the config file orion-mutate hands to StrykerJS: the user's config with the JSON report
    sent to a path this tool owns. A project config that cannot be read raises EngineError (never a silent default)."""
    if config is None:
        return '.orion-stryker.config.json', json.dumps(generated_config(runner))
    if config.suffix == '.json':
        try:
            data = json.loads(read_text(config))
        except (OSError, ValueError) as error:
            raise EngineError(f'{config.name} cannot be read as JSON ({error}); fix it or run Stryker manually.', 2)
        if not isinstance(data, dict):
            raise EngineError(f'{config.name} must contain a JSON object; fix it or run Stryker manually.', 2)
        data['jsonReporter'] = {**(data.get('jsonReporter') if isinstance(data.get('jsonReporter'), dict) else {}),
                                'fileName': OWNED_JS_REPORT}
        return '.orion-stryker.config.json', json.dumps(data)
    return '.orion-stryker.config.mjs', (
        f'import * as loaded from {json.dumps("./" + config.name)};\n'
        'const user = loaded.default;\n'
        "if (user === null || typeof user !== 'object' || Array.isArray(user)) {\n"
        f'  throw new Error({json.dumps("orion-mutate: " + config.name + " must export a default config object")});\n'
        '}\n'
        f'export default {{ ...user, jsonReporter: {{ ...(user.jsonReporter ?? {{}}), fileName: '
        f'{json.dumps(OWNED_JS_REPORT)} }} }};\n')


def js_mutate_arg(rel_lines):
    """`a.js:3-5,a.js:9-9,b.ts:1-2` (line ranges, relative to the package folder), or the bare file when new."""
    items = []
    for rel, lines in sorted(rel_lines.items()):
        items += [f'{rel}:{a}-{b}' for a, b in to_ranges(lines)] or [rel]
    return ','.join(items)


def js_command(node, bin_path, mutate, jobs, config_file=None):
    command = [node, str(bin_path), 'run', '--mutate', mutate, '--reporters', 'json', '--concurrency', str(jobs)]
    if config_file:
        command.append(str(config_file))  # StrykerJS takes the config file as its positional argument
    return command


# ---------------------------------------------------------------------------------------------- running

def link_node_modules(host, root, work, folder):
    """Link the project's node_modules (the package folder and every folder above it) into the copy."""
    current = folder
    while True:
        source = root / current / 'node_modules' if current else root / 'node_modules'
        target = work / current / 'node_modules' if current else work / 'node_modules'
        if source.is_dir() and not target.exists() and not os.path.lexists(target):
            target.parent.mkdir(parents=True, exist_ok=True)
            host.make_link(source, target)
        if not current:
            return
        current = posixpath.dirname(current)


def failure(output, code):
    """Turn a failed tool run into an EngineError: a red initial test run is exit 1, anything else exit 2."""
    lines = output.strip().splitlines()
    tail_lines = lines[-15:]
    first = next((l for l in lines if re.search(r'\b\w*Error\b|error:', l)), None)
    if first and first not in tail_lines:
        tail_lines = [first, '...', *tail_lines]  # the reason is often above a long stack trace
    tail = '\n'.join(tail_lines)
    if code is not None and INITIAL_RUN_FAILED.search(output):
        return EngineError(f'the baseline is not green (the tool\'s initial test run failed); fix it first. Last '
                           f'output:\n{tail}', 1)
    return EngineError(f'the tool stopped without a report (exit {code}). Last output:\n{tail}', 2)


def read_json_report(path):
    try:
        data = json.loads(read_text(path))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def make_to_rel(work, base_folder=''):
    """Report file keys are absolute (.NET) or relative to the run folder (StrykerJS): return repo-relative posix."""
    def to_rel(key):
        path = Path(key)
        if not path.is_absolute():
            return posixpath.normpath(posixpath.join(base_folder, key.replace('\\', '/'))) if base_folder \
                else posixpath.normpath(key.replace('\\', '/'))
        try:
            return path.resolve().relative_to(work.resolve()).as_posix()
        except (ValueError, OSError):
            return key.replace('\\', '/')
    return to_rel


def note(text, err=False):
    print(f'orion-mutate: {text}', file=sys.stderr if err else sys.stdout, flush=True)


def unmutated(rel, why, language=True):
    if language:
        note(f'language not supported for {posixpath.splitext(rel)[1]} file {rel}: {why}; it is not mutated.')
    else:
        note(f'not mutated: {rel} ({why})')


def drop_glob_names(root, selected):
    """Files whose path has a glob or list character cannot be passed safely to --mutate: say so and count their
    lines as skipped. Return (kept, skipped lines)."""
    kept, skipped = {}, 0
    for rel, lines in selected.items():
        if GLOB_CHARS.search(rel):
            unmutated(rel, 'its path has a glob or comma character the tool would misread', language=False)
            skipped += len(lines_of(root, rel, lines))
        else:
            kept[rel] = lines
    return kept, skipped


def plan_engine(name, root, files, selected):
    """Decide what is really mutable before any tool or runtime is looked for. Files that belong to no mutable
    project get a note and are left out; they never change the exit code. Return {'groups', 'selected', 'skipped'}; the
    groups are empty when nothing is left (the skipped lines are still counted)."""
    selected, skipped = drop_glob_names(root, selected)
    if name == 'dotnet':
        groups, problems = plan_dotnet(root, files, selected)
    else:
        groups, problems = plan_js(files, selected)
    for problem in problems:
        rel, _, why = problem.partition(': ')
        unmutated(rel, why.rstrip('.'))
    if name == 'js':
        for folder in sorted(groups):
            if existing_config(root / folder) is None and detect_runner(read_package(root / folder / 'package.json')) is None:
                for rel in groups.pop(folder):
                    unmutated(rel, f'{folder or "."}/package.json names no supported test runner (vitest, jest, mocha, '
                              'jasmine) and there is no stryker config')
    members = {rel for group in groups.values() for rel in group}
    return {'groups': groups, 'selected': {r: v for r, v in selected.items() if r in members}, 'skipped': skipped}


def owned_report(expected):
    """The mutation report at the one path this tool told the engine to write, or None. The path is never
    searched around: a missing report is an error, not a reason to pick some other JSON file."""
    data = read_json_report(expected)
    return data if data is not None and 'schemaVersion' in data and isinstance(data.get('files'), dict) else None


def clear_report(expected):
    """No report can exist before the run: remove one a committed file left at the owned path."""
    if os.path.lexists(expected):
        expected.unlink()


def no_report(tool, expected, code, output):
    """A tool run that left no report is never 'nothing to mutate' (both tools write an empty one then)."""
    error = failure(output, code)
    if error.code == 1 or code != 0:
        return error  # a red baseline, or a crash: failure() already says what happened
    return EngineError(f'{tool} finished (exit {code}) but wrote no mutation report at {expected}; '
                       f'the counts cannot be trusted. Last output:\n'
                       + '\n'.join(output.strip().splitlines()[-15:]), 2)


def run_dotnet(host, root, files, plan, work, budget, jobs, timeout):
    """Return (Report, skipped lines). Raise EngineError for a problem that stops the whole engine."""
    if shutil.which('dotnet') is None:
        raise EngineError('the .NET SDK (`dotnet`) is not on PATH; install it to mutate C# files.')
    groups, selected = plan['groups'], plan['selected']
    per_file = {rel: lines_of(root, rel, selected[rel]) for group in groups.values() for rel in group}
    kept, skipped = cap_lines(per_file, budget)
    total = Report()
    for number, ((test_proj, proj), rels) in enumerate(sorted(groups.items())):
        rel_lines = {rel: kept[rel] for rel in rels if rel in kept}
        if not rel_lines:
            continue
        test_dir = root / posixpath.dirname(test_proj)
        if find_manifest(root, test_dir) is None:
            raise EngineError(INSTALL_DOTNET)
        patterns = dotnet_patterns(work, proj, rel_lines)
        out_dir = work / '.orion-stryker-out' / f'net{number}'
        run_dir = work / posixpath.dirname(test_proj)
        restore, text = host.run_command(['dotnet', 'tool', 'restore'], run_dir, None, timeout, capture=True)
        if restore != 0:
            raise EngineError('`dotnet tool restore` failed (is the local manifest complete and the NuGet source '
                              'reachable?). Last output:\n' + '\n'.join(text.strip().splitlines()[-10:]))
        command = dotnet_command(posixpath.basename(proj), patterns, out_dir, jobs)
        expected = out_dir / 'reports' / 'mutation-report.json'
        clear_report(expected)
        code, output = host.run_command(command, run_dir, None, timeout, capture=True)
        if code is None:
            raise EngineError(f'Stryker.NET exceeded --engine-timeout ({timeout:.0f} s) and was killed with its '
                              'process tree; narrow the change or raise the limit.')
        data = owned_report(expected)
        if data is None:
            raise no_report('Stryker.NET', expected, code, output)
        total.merge(parse_report(data, make_to_rel(work)))
    return total, skipped + plan['skipped']


def run_js(host, root, files, plan, work, budget, jobs, timeout):
    node = shutil.which('node')
    if node is None:
        raise EngineError('`node` is not on PATH; install Node.js to mutate JavaScript or TypeScript files.')
    groups, selected = plan['groups'], plan['selected']
    per_file = {rel: lines_of(root, rel, selected[rel]) for group in groups.values() for rel in group}
    kept, skipped = cap_lines(per_file, budget)
    total, worst = Report(), 0
    for number, (folder, rels) in enumerate(sorted(groups.items())):
        rel_lines = {rel: kept[rel] for rel in rels if rel in kept}
        if not rel_lines:
            continue
        try:
            report = run_js_package(host, root, files, work, folder, rel_lines, number, node, jobs, timeout)
        except EngineError as error:
            note(f'{folder or "."}: {error}', err=True)
            worst = max(worst, error.code)
            continue
        total.merge(report)
    if worst:
        raise EngineError('some changed JavaScript or TypeScript packages could not be mutated (see above)', worst)
    return total, skipped + plan['skipped']


def run_js_package(host, root, files, work, folder, rel_lines, number, node, jobs, timeout):
    package = read_package(root / folder / 'package.json')
    bin_path = find_stryker_js(root, folder)
    config = existing_config(root / folder)
    own = json_config(config)
    runner = own.get('testRunner') if config else detect_runner(package)
    label = folder or '.'
    if runner == 'karma':
        raise EngineError(f'{label}: the Karma runner (Angular) is not supported by orion-mutate; run Stryker '
                          'manually: https://stryker-mutator.io/docs/stryker-js/karma-runner/', 2)
    if bin_path is None:
        raise EngineError(INSTALL_JS.format(pkg=label, runner=runner or 'vitest'), 2)
    if runner and runner not in VERIFIED_RUNNERS:
        print(f'orion-mutate: {label}: the {runner} runner is not verified by orion-mutate; results are best effort.')
    run_dir = work / folder if folder else work
    relative = {posixpath.relpath(rel, folder or '.'): lines for rel, lines in rel_lines.items()}
    link_node_modules(host, root, work, folder)
    name, text = wrapper_config(config, runner)
    config_file = run_dir / name
    config_file.write_text(text, encoding='utf-8')
    expected = run_dir / OWNED_JS_REPORT
    clear_report(expected)
    bin_in_work = work.joinpath(*(Path(bin_path).relative_to(root).parts))
    command = js_command(node, bin_in_work, js_mutate_arg(relative), jobs, config_file)
    code, output = host.run_command(command, run_dir, None, timeout, capture=True)
    if code is None:
        raise EngineError(f'StrykerJS exceeded --engine-timeout ({timeout:.0f} s) and was killed with its process '
                          'tree; narrow the change or raise the limit.', 2)
    data = owned_report(expected)
    if data is None:
        raise no_report('StrykerJS', expected, code, output)
    return parse_report(data, make_to_rel(work, folder))


ENGINES = {'dotnet': ('csharp', run_dotnet), 'js': ('javascript', run_js)}


def run_engines(host, args, root, files, plans, per_line, max_mutants, jobs):
    """Run each selected engine on a disposable copy. Return (exit code, [(language, data dict)])."""
    timeout = args.engine_timeout
    budget = max(1, math.ceil(max_mutants / per_line))
    base = args.workdir or host.read_settings(root).get('mutate_workdir')
    if base is not None and not isinstance(base, str):
        raise host.UsageError('mutate_workdir in .claude/orion.json must be a string')
    work, held = host.create_work(root, base)
    watched = host.project_state(root)
    code, collected = 0, []
    try:
        host.copy_tree(root, files, work)
        for name, plan in plans.items():
            language, runner = ENGINES[name]
            note(f'[{language}]')
            started = time.monotonic()
            try:
                report, skipped = runner(host, root, files, plan, work, budget, jobs, timeout)
            except EngineError as error:
                note(str(error), err=True)
                code = max(code, error.code)
                continue
            seconds = time.monotonic() - started
            print_report(report, seconds, skipped)
            collected.append((language, report_data(report, seconds, skipped)))
        if host.tripped(root, watched, 'the mutation tool runs'):
            code = max(code, 2)
    finally:
        host.remove_work(work, root, held)
    return code, collected


def plan_engines(root, files, engines):
    """({engine: plan} for the engines that have something mutable, lines skipped in the others). Those already
    printed their notes."""
    plans = {name: plan_engine(name, root, files, selected) for name, selected in engines.items()}
    dropped = sum(plan['skipped'] for plan in plans.values() if not plan['groups'])
    if dropped:
        note(f'{dropped} changed lines were not mutated (see the notes above).')
    return {name: plan for name, plan in plans.items() if plan['groups']}, dropped
