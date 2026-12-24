"""orion-mutate: mutation testing of only the lines changed since a git ref (standard library only).
Python is mutated by this file; C# by Stryker.NET and JavaScript/TypeScript by StrykerJS (orion_mutate_stryker.py,
see "Other languages" below). One command, one summary line per language.

  orion-mutate --base <git ref> [--per-line N] [--max-mutants M] [--jobs N] [--timeout-factor F]
               [--min-timeout S] [--priority low|normal] [--test-command "..."] [--json out.json] [--paths GLOB ...]

Method (Google, "Practical Mutation Testing at Scale", IEEE TSE 2021): mutate only the lines added or changed
between --base and the working tree, skip arid lines (logging, print, docstrings, imports, f-strings), and cap the
mutants per line (default 2, or `mutants_per_line` in .claude/orion.json), choosing operators in priority order:
comparison, boolean, arithmetic sign, constant boundary, return value, negated if, removed call statement.
A review is capped at --max-mutants (default 30, or `mutate_max` in .claude/orion.json): the candidates are taken by
operator priority (every operator present keeps at least one place, two if room allows), spread over the files and lines (round-robin), and the number skipped by the cap is printed.
Mutants run in parallel, --jobs N at a time (default: half the logical processors (threads), or `mutate_jobs`); every job has its own
disposable copy of the whole project on disk (the extra copies are made from the first one), so two mutants never
share a file. Use --jobs 1 when the tests share state outside the copy (a fixed port, a file, a database). The
mutant timeout comes from one unloaded baseline run, so after the parallel phase each mutant that timed out is run
again alone and only that run counts (the number re-checked is printed).

Lock: the command line takes the machine-wide heavy-run lock of orion-run (orion_run.py) for the whole run and waits
for it up to --wait-max minutes (default 60, exit 75 after that); main() takes none, so tests can call it.

Priority: test runs start at low CPU priority by default (--priority normal, or `mutate_priority` in
.claude/orion.json; the flag wins), so the machine stays usable. Windows: BELOW_NORMAL in the creation flags and as a
Job Object limit (it covers grandchildren, and a member cannot raise it). POSIX: the orchestrator lowers its own nice
by 10 once (every child inherits it); on Python 3.11+ jobs use a process group instead of a new session, so on Linux
all jobs share the orchestrator's autogroup (one CPU share instead of one each). Nice only orders threads inside an
autogroup, so it does not make the jobs yield to the user's other programs; systemd cgroups override autogroup; before
Python 3.11 each job is still its own session. Only the CPU priority
is lowered: disk I/O and memory pressure are NOT covered (each job is a full copy of the project), so keep --jobs
modest. If the priority cannot be set, the run continues at normal priority and prints one note.

Safety: the project is never written. The working tree (tracked and untracked, not ignored files; links and
junctions are skipped) is copied once to a disposable folder in the system temp folder; each mutant is written into
that copy, tested, and restored. Every copy is removed at the end without following links or junctions, also after
an error or Ctrl-C; a timeout or an abort kills the whole process tree of the test run (a process group on POSIX, a
Job Object on Windows, which also reaches a grandchild whose parent already exited).
The baseline (no mutation) must be green first; if not, the run stops with exit code 1.
Guards against the tests importing or writing the project instead of the copy: (1) before any test runs, each
module to mutate must resolve inside the copy in the tests' own environment; (2) a canary breaks the module in the
copy and the tests must load it (once, in the first copy; the other copies repeat only the resolution probe); (3) a tripwire compares the project's files before and after each test run.
Accepted residuals, caught but not prevented (exit 2, the files are named, after ONE test run, which equals one
normal run of the project's own suite): a namespace package that nothing can resolve by name, an import hook
registered by the project's conftest.py, and a pytest plugin loaded through `-p` or `addopts`.

Other languages (`.cs`: Stryker.NET, `dotnet stryker`; `.js .jsx .mjs .cjs .ts .tsx .vue`: StrykerJS, Vitest first):
a change set with several languages runs each engine, one after the other, and the exit code is the highest of them.
The tools are never installed by orion-mutate: when one is missing it exits 2 and says how to install it locally.
They run in the same kind of disposable copy (node_modules is linked into it, not copied). They have no max-mutants
option, so the cap limits the changed lines passed (ceil(max_mutants / per_line) per language) and --engine-timeout
kills a run that takes too long. Counting and the cap are explained at the top of orion_mutate_stryker.py:
NoCoverage counts as survived (its line is marked [no coverage]); CompileError, RuntimeError and Ignored are not
killed by a test and are printed on one separate line.

Output: `mutants=N killed=K survived=S timeout=T seconds=X` (killed includes timeouts: a mutant that hangs the tests
is detected, after a re-run alone), then one line per survivor: `file:line operator before -> after`.
Exit codes: 0 finished (survivors do not change it) or nothing to mutate, 1 red baseline, 2 invalid use, no git, or an
environment problem (a missing tool or runtime, an unsupported runner, a hung or crashed tool).
"""
import argparse
import ast
import bisect
import codecs
import fnmatch
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I drops the script folder; this one is the plugin's own
import orion_mutate_stryker as stryker  # noqa: E402
import orion_run as heavy_run  # noqa: E402

DEFAULT_PER_LINE = 2
DEFAULT_MAX_MUTANTS = 30
MAX_JOBS = 64
POLL_S = 0.2
DEFAULT_TIMEOUT_FACTOR = 10.0
DEFAULT_MIN_TIMEOUT_S = 10.0
BASELINE_TIMEOUT_S = 1800
SETTINGS = Path('.claude') / 'orion.json'
SNIPPET_MAX = 60
PRIORITIES = ('low', 'normal')
DEFAULT_PRIORITY = 'low'
POSIX_NICE_INCREMENT = 10
LOW_PRIORITY = DEFAULT_PRIORITY == 'low'  # set once per run by apply_priority(); read by spawn and run_command
_niced = None  # None: not tried yet; True: nice lowered; False: it failed
NOTE_PREFIX = 'orion-mutate'  # orion_run sets its own name when it reuses this module's process code
_noted = set()
_note_lock = threading.Lock()
# Operators in priority order.
OPERATORS = ('comparison', 'boolean', 'arithmetic', 'constant', 'return', 'negate-if', 'remove-call')
PRIORITY = {name: i for i, name in enumerate(OPERATORS)}
OPERATOR_FLOOR = 2  # places every operator present gets in the cap before priority fills the rest
# Source extensions of languages with no engine: reported as unsupported (documentation, data and config are ignored).
OTHER_CODE_SUFFIXES = {'.java', '.go', '.rs', '.rb', '.php', '.c', '.cc', '.cpp',
                       '.h', '.hpp', '.kt', '.swift', '.scala', '.sh', '.ps1'}
ARID_CALL_NAMES = {'print', 'logging', 'logger', 'log', 'warnings'}
SKIP_DIRS = {'__pycache__', '.git', '.pytest_cache', '.mypy_cache', '.ruff_cache'}
COMPARE_SWAP = {ast.Lt: (b'<', b'<='), ast.LtE: (b'<=', b'<'), ast.Gt: (b'>', b'>='), ast.GtE: (b'>=', b'>'),
                ast.Eq: (b'==', b'!='), ast.NotEq: (b'!=', b'==')}
ARITH_SWAP = {ast.Add: (rb'\+', b'-'), ast.Sub: (rb'-', b'+'), ast.Mult: (rb'\*', b'/'), ast.Div: (rb'/', b'*')}
AUG_SWAP = {ast.Add: (rb'\+=', b'-='), ast.Sub: (rb'-=', b'+=')}


class UsageError(Exception):
    pass


# ---------------------------------------------------------------------------------------------- git and files

def git(root, *args, check=True):
    done = subprocess.run(['git', '--literal-pathspecs', '-C', str(root), '-c', 'core.quotepath=false', *args],
                          capture_output=True)
    if check and done.returncode != 0:
        raise UsageError('git ' + ' '.join(args[:2]) + ' failed: ' + done.stderr.decode('utf-8', 'replace').strip())
    return done.stdout


def project_root(start):
    done = subprocess.run(['git', '-C', str(start), 'rev-parse', '--show-toplevel'], capture_output=True)
    if done.returncode != 0:
        raise UsageError('not inside a git repository (the changed lines come from git diff)')
    return Path(done.stdout.decode('utf-8').strip())


REPARSE_POINT = 0x400  # Windows FILE_ATTRIBUTE_REPARSE_POINT: symlinks, junctions, mount points, cloud placeholders


def is_link(path):
    """True for a symlink, a junction or any Windows reparse point (fail closed: never followed, never copied)."""
    if os.path.islink(path) or (hasattr(os.path, 'isjunction') and os.path.isjunction(path)):
        return True
    try:
        return bool(getattr(os.lstat(path), 'st_file_attributes', 0) & REPARSE_POINT)
    except OSError:
        return False


def changed_lines(root, base):
    """Return {relative posix path: set of changed line numbers, or None when the whole file is new}."""
    if base.startswith('-') or '..' in base or git(root, 'rev-parse', '--verify', '--quiet', '--end-of-options',
                                                  base + '^{commit}', check=False).strip() == b'':
        raise UsageError(f'--base {base!r} is not a commit in this repository (a range or an option is not a ref)')
    names = git(root, 'diff', '--name-only', '-z', '--no-renames', '--diff-filter=AMT', '--end-of-options',
                base).split(b'\0')
    result = {}
    for raw in filter(None, names):
        rel = raw.decode('utf-8')
        patch = git(root, 'diff', '-U0', '--no-color', '--no-ext-diff', '--no-renames', '--end-of-options', base,
                    '--', rel)
        lines = set()
        for hunk in re.finditer(rb'^@@ -\S+ \+(\d+)(?:,(\d+))? @@', patch, re.M):
            start = int(hunk.group(1))
            count = 1 if hunk.group(2) is None else int(hunk.group(2))
            lines.update(range(start, start + count))
        result[rel] = lines
    untracked = git(root, 'ls-files', '-z', '--others', '--exclude-standard').split(b'\0')
    for raw in filter(None, untracked):
        result.setdefault(raw.decode('utf-8'), None)
    return result


def is_test_path(rel):
    parts = rel.split('/')
    name = parts[-1]
    return (name.startswith('test_') or name.endswith('_test.py') or name == 'conftest.py'
            or any(p in ('tests', 'test') for p in parts[:-1]))


# ---------------------------------------------------------------------------------------------- mutants

class Mutant:
    def __init__(self, rel, line, operator, start, end, before, after, column=0):
        self.rel, self.line, self.operator, self.column = rel, line, operator, column
        self.start, self.end, self.before, self.after = start, end, before, after
        self.status = None  # killed | survived | timeout

    def sort_key(self):
        return self.rel, self.line, self.column, PRIORITY[self.operator]

    def label(self):
        return (f'{self.rel}:{self.line} {self.operator} {snippet(self.before)} -> {snippet(self.after)} '
                f'(col {self.column})')


def snippet(raw):
    text = ' '.join(raw.decode('utf-8', 'replace').split())
    return text if len(text) <= SNIPPET_MAX else text[:SNIPPET_MAX - 3] + '...'


def is_arid_statement(node):
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return True
    if isinstance(node, ast.Expr):
        value = node.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return True
        if isinstance(value, ast.Call):
            part = value.func  # walk the dotted chain only (a.b.c); arguments and call results are not part of it
            while isinstance(part, ast.Attribute):
                if part.attr.lower() in ARID_CALL_NAMES:
                    return True
                part = part.value
            if isinstance(part, ast.Name) and part.id.lower() in ARID_CALL_NAMES:
                return True
    return False


def is_text(node):
    return isinstance(node, (ast.JoinedStr, ast.Constant)) and (
        isinstance(node, ast.JoinedStr) or isinstance(node.value, (str, bytes)))


def annotation_ids(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            for arg in args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg]:
                if arg is not None and arg.annotation is not None:
                    found.add(id(arg.annotation))
            if getattr(node, 'returns', None) is not None:
                found.add(id(node.returns))
        elif isinstance(node, ast.AnnAssign):
            found.add(id(node.annotation))
    return found


class FileMutator:
    """Finds the mutation candidates of one Python source (bytes), restricted to the changed lines."""

    def __init__(self, rel, source, changed):
        self.rel, self.src, self.changed = rel, source, changed
        self.starts, total = [], 0
        for chunk in source.splitlines(keepends=True):
            self.starts.append(total)
            total += len(chunk)
        self.candidates = []

    def off(self, line, col):
        return self.starts[line - 1] + col

    def span(self, node):
        return self.off(node.lineno, node.col_offset), self.off(node.end_lineno, node.end_col_offset)

    def line_of(self, offset):
        return bisect.bisect_right(self.starts, offset)

    def add(self, operator, start, end, after):
        line = self.line_of(start)
        if self.changed is not None and line not in self.changed:
            return
        column = start - self.starts[line - 1] + 1
        self.candidates.append(Mutant(self.rel, line, operator, start, end, self.src[start:end], after, column))

    def gap_match(self, left, right, pattern):
        """Find an operator between two nodes (comments masked); return its absolute span or None."""
        lo, hi = self.span(left)[1], self.span(right)[0]
        gap = re.sub(rb'#[^\r\n]*', lambda m: b' ' * len(m.group()), self.src[lo:hi])
        found = re.search(pattern, gap)
        return (lo + found.start(), lo + found.end()) if found else None

    def collect(self, tree):
        skip = annotation_ids(tree)

        def visit(node):
            if id(node) in skip or isinstance(node, ast.JoinedStr) or is_arid_statement(node):
                return
            if hasattr(node, 'lineno') and hasattr(node, 'end_lineno'):
                self.mutate(node)
            for child in ast.iter_child_nodes(node):
                visit(child)

        visit(tree)

    def mutate(self, node):
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            for i, op in enumerate(node.ops):
                if type(op) in COMPARE_SWAP:
                    old, new = COMPARE_SWAP[type(op)]
                    found = self.gap_match(operands[i], operands[i + 1], re.escape(old))
                    if found:
                        self.add('comparison', *found, new)
        elif isinstance(node, ast.BoolOp):
            old, new = (rb'\band\b', b'or') if isinstance(node.op, ast.And) else (rb'\bor\b', b'and')
            for left, right in zip(node.values, node.values[1:]):
                found = self.gap_match(left, right, old)
                if found:
                    self.add('boolean', *found, new)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            start = self.span(node)[0]
            self.add('boolean', start, start + 3, b'')
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            start = self.span(node)[0]
            self.add('arithmetic', start, start + 1, b'')
        elif isinstance(node, ast.BinOp) and type(node.op) in ARITH_SWAP and not (is_text(node.left) or is_text(node.right)):
            pattern, new = ARITH_SWAP[type(node.op)]
            found = self.gap_match(node.left, node.right, pattern)
            if found:
                self.add('arithmetic', *found, new)
        elif isinstance(node, ast.AugAssign) and type(node.op) in AUG_SWAP and not is_text(node.value):
            pattern, new = AUG_SWAP[type(node.op)]
            found = self.gap_match(node.target, node.value, pattern)
            if found:
                self.add('arithmetic', *found, new)
        elif isinstance(node, ast.Constant) and type(node.value) is int:
            start, end = self.span(node)
            if re.fullmatch(rb'\d+', self.src[start:end]):
                self.add('constant', start, end, str(1 if node.value == 0 else 0 if node.value == 1
                                                     else node.value + 1).encode())
        elif isinstance(node, ast.Return) and node.value is not None:
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, bool):
                self.add('return', *self.span(value), b'False' if value.value else b'True')
            elif not (isinstance(value, ast.Constant) and value.value is None):
                self.add('return', *self.span(value), b'None')
        elif isinstance(node, (ast.If, ast.While, ast.IfExp)):
            start, end = self.span(node.test)
            self.add('negate-if', start, end, b'not (' + self.src[start:end] + b')')
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            self.add('remove-call', *self.span(node), b'pass')


def apply(source, mutant):
    return source[:mutant.start] + mutant.after + source[mutant.end:]


def mutants_for(rel, source, changed, per_line):
    """Mutants of one file: at most per_line per line, operators in priority order, each one compiling."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return [], f'{rel}: does not parse, skipped'
    finder = FileMutator(rel, source, changed)
    finder.collect(tree)
    by_line, seen = {}, set()
    for mutant in sorted(finder.candidates, key=lambda m: (m.line, PRIORITY[m.operator], m.start)):
        key = (mutant.start, mutant.end, mutant.after)
        if key in seen:
            continue
        seen.add(key)
        chosen = by_line.setdefault(mutant.line, [])
        if len(chosen) >= per_line:
            continue
        try:
            compile(apply(source, mutant), rel, 'exec')
        except (SyntaxError, ValueError):
            continue
        chosen.append(mutant)
    return [m for line in sorted(by_line) for m in by_line[line]], None


def spread_order(count):
    """Indexes 0..count-1 so that any prefix is spread evenly over the range (bit-reversal order)."""
    width = max(count - 1, 1).bit_length()
    return sorted(range(count), key=lambda i: int(format(i, f'0{width}b')[::-1], 2))


def cap_mutants(mutants, limit):
    """Choose at most `limit` mutants. Every operator present gets OPERATOR_FLOOR places first (one each, then a
    second each, in priority order), so a low-priority operator is not starved; the rest goes by operator priority.
    Inside an operator the order is a round-robin over the files, and inside a file over its lines (spread evenly,
    one mutant per line before a second one), so a big function cannot use the whole budget. Return (chosen, number
    skipped), chosen in file, line, column order."""
    if len(mutants) <= limit:
        return sorted(mutants, key=Mutant.sort_key), 0
    per_operator = []
    for priority in range(len(OPERATORS)):
        files = {}
        for mutant in sorted((m for m in mutants if PRIORITY[m.operator] == priority), key=Mutant.sort_key):
            files.setdefault(mutant.rel, {}).setdefault(mutant.line, []).append(mutant)
        queues = []
        for lines in files.values():
            by_line = [lines[n] for n in sorted(lines)]
            by_line = [by_line[i] for i in spread_order(len(by_line))]
            queues.append([line[layer] for layer in range(max(map(len, by_line))) for line in by_line
                           if layer < len(line)])
        ordered = []
        for turn in range(max(map(len, queues), default=0)):
            ordered.extend(q[turn] for q in queues if turn < len(q))
        per_operator.append(ordered)
    ordered = [m for layer in range(OPERATOR_FLOOR) for found in per_operator for m in found[layer:layer + 1]]
    ordered += [m for found in per_operator for m in found[OPERATOR_FLOOR:]]
    return sorted(ordered[:limit], key=Mutant.sort_key), len(mutants) - limit


# ---------------------------------------------------------------------------------------------- tests and copy

def safe_rmtree(path):
    """Remove a folder or file without following symlinks or junctions: a link is removed itself, never its target."""
    path = str(path)
    if is_link(path):
        _remove_link(path)
        return
    if not os.path.isdir(path):
        _remove_file(path)
        return
    with os.scandir(path) as entries:
        children = list(entries)
    for entry in children:
        if is_link(entry.path):
            _remove_link(entry.path)
        elif entry.is_dir(follow_symlinks=False):
            safe_rmtree(entry.path)
        else:
            _remove_file(entry.path)
    os.rmdir(path)


REMOVE_ATTEMPTS = 5
REMOVE_RETRY_S = 0.1
WORK_PREFIX = 'orion-mutate-'
WORK_MARKER = '.orion-mutate-work'


def _remove_link(path):
    try:
        os.unlink(path)  # a symlink (file or folder link on POSIX)
    except OSError:
        os.rmdir(path)  # a junction or a folder symlink on Windows: removes the link only


def _remove_file(path):
    for attempt in range(REMOVE_ATTEMPTS):
        try:
            os.unlink(path)
            return
        except PermissionError:
            if os.lstat(path).st_nlink > 1:
                raise  # a hard link shares its read-only attribute with a file outside the copy: never clear it
            try:
                os.chmod(path, stat.S_IWRITE)  # read-only file
            except OSError:
                pass
            if attempt == REMOVE_ATTEMPTS - 1:
                raise
            time.sleep(REMOVE_RETRY_S)  # a file held briefly by an antivirus or indexer on Windows


def _chain(path):
    """The path and all its ancestors, as written and as resolved."""
    for start in (os.path.abspath(path), os.path.realpath(path)):
        current = start
        while True:
            yield current
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent


def same_file(a, b, on_error):
    """File identity. A failed stat has no safe default, so the caller states it: True for an exclusion check
    (refuse when unsure), False for a membership proof (accept only when proven)."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return on_error


def inside(child, parent, on_error=True):
    """True when child is parent or lies under it, decided by file identity (aliases, 8.3 names, junctions,
    subst drives and mixed case all resolve to the same file), not by comparing text. Fails CLOSED: when a path
    cannot be examined it counts as inside, so the caller refuses (pass on_error=False to prove membership)."""
    return any(same_file(candidate, parent, on_error) for candidate in _chain(child))


def contained(child, parent):
    """Text check that a path written by this tool stays under its destination (no `..` escape)."""
    child, parent = os.path.normcase(os.path.abspath(child)), os.path.normcase(os.path.abspath(parent))
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def refuse_alias_path(path):
    """UNC and extended-length paths (\\\\?\\, \\\\localhost\\C$) are refused for the work base: fail closed."""
    if str(path).startswith('\\\\'):
        raise UsageError(f'the temp folder {str(path)!r} is a UNC or extended-length path; use a plain local path')


def work_base(workdir=None):
    """The folder that holds the disposable copy: --workdir / mutate_workdir, else the system temp folder."""
    base = os.path.abspath(workdir) if workdir else tempfile.gettempdir()
    refuse_alias_path(base)
    if not os.path.isdir(base) or is_link(base):
        raise UsageError(f'the work folder {base!r} must be an existing real folder (not a link)')
    return base


def create_work(root, base=None):
    """Create the disposable folder; refuse a base that overlaps the project (a copy into itself).
    Returns (work folder, the validated base that holds it)."""
    base = work_base(base)
    if inside(base, root):  # the project may live under the base; the base must not live in the project
        raise UsageError('the temp folder overlaps the project; use --workdir or TMPDIR/TEMP outside it')
    work = Path(tempfile.mkdtemp(prefix=WORK_PREFIX, dir=base))
    (work / WORK_MARKER).write_bytes(b'')
    return work, base


def remove_work(work, root, base=None):
    """Delete the disposable folder, only if it is provably ours. Never raises: a leftover is reported."""
    try:
        ours = (work.name.startswith(WORK_PREFIX) and (work / WORK_MARKER).is_file() and not is_link(work)
                and same_file(work.parent, base or tempfile.gettempdir(), False)
                and not inside(work, root) and not inside(root, work))
        if not ours:
            print(f'orion-mutate: not deleting {work}: it is not a folder this run created', file=sys.stderr)
            return False
        with os.scandir(work) as entries:
            children = [e.path for e in entries if e.name != WORK_MARKER]
        for child in children:  # the marker goes last, so a partial delete can be retried and is still provably ours
            safe_rmtree(child)
        _remove_file(str(work / WORK_MARKER))
        os.rmdir(work)
        return True
    except OSError as error:
        print(f'orion-mutate: could not remove the temp copy {work} ({error}); delete it by hand', file=sys.stderr)
        return False


def copy_tree(root, files, dest):
    """Copy the listed files (relative posix paths); never copy links, junctions or anything under them."""
    checked = {}

    def under_link(rel):
        parent = ''
        for part in rel.split('/')[:-1]:
            parent = f'{parent}/{part}' if parent else part
            if parent not in checked:
                checked[parent] = is_link(root / parent)
            if checked[parent]:
                return True
        return False

    for rel in files:
        if any(p in SKIP_DIRS for p in rel.split('/')[:-1]):
            continue
        src = root / rel
        if is_link(src) or under_link(rel) or not src.is_file():
            continue
        target = dest / rel
        if not contained(target.parent, dest):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)


def tracked_files(root):
    listed = git(root, 'ls-files', '-z', '--cached', '--others', '--exclude-standard').split(b'\0')
    return sorted({raw.decode('utf-8') for raw in listed if raw})


def test_files_for(root, files, stem):
    """Test files that mention the module, directly or through a module that mentions it (one level)."""
    sources = {}
    for rel in files:
        if rel.endswith('.py'):
            try:
                sources[rel] = (root / rel).read_bytes()
            except OSError:
                continue

    def mentions(names):
        word = re.compile(rb'\b(?:' + b'|'.join(re.escape(n.encode()) for n in names) + rb')\b')
        return {rel for rel, text in sources.items() if word.search(text)}

    tests = {rel for rel in sources if is_test_path(rel) and rel.split('/')[-1] != 'conftest.py'}
    importers = {Path(rel).stem for rel in mentions([stem]) - tests if Path(rel).stem not in (stem, '__init__')}
    return sorted(mentions([stem, *importers]) & tests) if importers else sorted(mentions([stem]) & tests)


def fallback_tests(root):
    return ['tests'] if (root / 'tests').is_dir() else ['test'] if (root / 'test').is_dir() else ['.']


if os.name == 'nt':
    import ctypes
    from ctypes import wintypes

    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION_CLASS = 1
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    JOB_OBJECT_LIMIT_PRIORITY_CLASS = 0x0020
    BELOW_NORMAL_PRIORITY_CLASS = 0x4000
    PROCESS_SET_QUOTA_AND_TERMINATE = 0x0100 | 0x0001
    CREATE_SUSPENDED = 0x00000004
    TH32CS_SNAPTHREAD = 0x00000004
    THREAD_SUSPEND_RESUME = 0x0002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _ThreadEntry(ctypes.Structure):
        _fields_ = [('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD), ('th32ThreadID', wintypes.DWORD),
                    ('th32OwnerProcessID', wintypes.DWORD), ('tpBasePri', wintypes.LONG),
                    ('tpDeltaPri', wintypes.LONG), ('dwFlags', wintypes.DWORD)]

    class _BasicLimits(ctypes.Structure):
        _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64), ('PerJobUserTimeLimit', ctypes.c_int64),
                    ('LimitFlags', wintypes.DWORD), ('MinimumWorkingSetSize', ctypes.c_size_t),
                    ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                    ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD),
                    ('SchedulingClass', wintypes.DWORD)]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [('BasicLimitInformation', _BasicLimits), ('IoInfo', ctypes.c_uint64 * 6),
                    ('ProcessMemoryLimit', ctypes.c_size_t), ('JobMemoryLimit', ctypes.c_size_t),
                    ('PeakProcessMemoryUsed', ctypes.c_size_t), ('PeakJobMemoryUsed', ctypes.c_size_t)]

    class _BasicAccounting(ctypes.Structure):
        _fields_ = [('TotalUserTime', ctypes.c_int64), ('TotalKernelTime', ctypes.c_int64),
                    ('ThisPeriodTotalUserTime', ctypes.c_int64), ('ThisPeriodTotalKernelTime', ctypes.c_int64),
                    ('TotalPageFaultCount', wintypes.DWORD), ('TotalProcesses', wintypes.DWORD),
                    ('ActiveProcesses', wintypes.DWORD), ('TotalTerminatedProcesses', wintypes.DWORD)]

    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _kernel32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                                                    wintypes.LPVOID]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.Thread32First.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    _kernel32.Thread32Next.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    _kernel32.OpenThread.restype = wintypes.HANDLE
    _kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.ResumeThread.restype = wintypes.DWORD
    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]


def note_once(message):
    """Print a note a single time per run (it can be raised from several job threads)."""
    with _note_lock:
        if message in _noted:
            return
        _noted.add(message)
    print(f'{NOTE_PREFIX}: {message}')


def _set_job_limits(job, low):
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if low:
        limits.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_PRIORITY_CLASS
        limits.BasicLimitInformation.PriorityClass = BELOW_NORMAL_PRIORITY_CLASS
    return bool(_kernel32.SetInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                                                  ctypes.byref(limits), ctypes.sizeof(limits)))


def _assign_to_job(job, proc):
    """Windows: set KILL_ON_JOB_CLOSE (and, when LOW_PRIORITY, the BELOW_NORMAL priority class, which applies to every
    process in the job) on the job and put the (suspended) process in it. True on success. If only the priority
    limit is refused, the job is set again without it and a note is printed: the run never fails because of priority."""
    process = _kernel32.OpenProcess(PROCESS_SET_QUOTA_AND_TERMINATE, False, proc.pid)
    if not process:
        return False
    try:
        if not _set_job_limits(job, LOW_PRIORITY):
            if not LOW_PRIORITY or not _set_job_limits(job, False):
                return False
            note_once('could not set a low priority limit on the job; the processes keep the priority they were '
                      'created with (use --priority normal to silence this note)')
        return bool(_kernel32.AssignProcessToJobObject(job, process))
    finally:
        _kernel32.CloseHandle(process)


def _resume_process(proc):
    """Windows: resume the primary thread of a process created with CREATE_SUSPENDED. subprocess closes the thread
    handle, so the thread is found through a toolhelp snapshot (the process is suspended: it has exactly one
    thread). Raises OSError if no thread could be resumed."""
    snapshot = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if snapshot is None or snapshot == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    resumed = False
    try:
        entry = _ThreadEntry()
        entry.dwSize = ctypes.sizeof(entry)
        more = _kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == proc.pid:
                thread = _kernel32.OpenThread(THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if thread:
                    try:
                        resumed = _kernel32.ResumeThread(thread) != 0xFFFFFFFF or resumed
                    finally:
                        _kernel32.CloseHandle(thread)
                if resumed:
                    break  # a suspended process has exactly one thread: stop scanning the whole system
            more = _kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snapshot)
    if not resumed:
        raise OSError(f'could not resume the suspended process {proc.pid}')


def _kill_suspended(proc, job):
    """Kill a child that must not run: close the job first (kills every member, so a grandchild holding the output
    pipe cannot block communicate()), then the process itself (it may not be in the job yet)."""
    _kernel32.CloseHandle(job)
    proc.kill()  # TerminateProcess works on a suspended process
    proc.communicate()


def spawn(command, kwargs):
    """Start the command and return (process, job). On Windows the child is created suspended, put in a Job Object
    that kills every member when it is terminated or closed, and only then resumed: it runs no instruction (so it
    cannot spawn a grandchild) before it is a member. A grandchild whose parent already exited is still a member,
    which `taskkill /T` (it walks parent links) misses. Microsoft docs: CreateProcess (CREATE_SUSPENDED),
    AssignProcessToJobObject (children inherit the job), CreateToolhelp32Snapshot / ResumeThread.
    If the job cannot be created or the process cannot be assigned, the suspended child is killed (never left
    suspended) and the command is started again without a job, so kill_tree falls back to `taskkill /T`.
    If anything fails or is interrupted after the child exists (resume, Ctrl-C), the child is killed, the job is
    closed and the error is raised. A low priority (LOW_PRIORITY) is also passed in the creation flags, so the child
    is low before it is resumed, in the fallback too. POSIX: plain Popen, job is None."""
    if os.name != 'nt':
        return subprocess.Popen(command, **kwargs), None
    if LOW_PRIORITY:
        kwargs = {**kwargs, 'creationflags': kwargs.get('creationflags', 0) | subprocess.BELOW_NORMAL_PRIORITY_CLASS}
    job = _kernel32.CreateJobObjectW(None, None)
    if job:
        try:
            proc = subprocess.Popen(command, **{**kwargs, 'creationflags': kwargs.get('creationflags', 0)
                                                | CREATE_SUSPENDED})
        except BaseException:
            _kernel32.CloseHandle(job)  # no child to clean up
            raise
        try:
            if _assign_to_job(job, proc):
                _resume_process(proc)
                return proc, job
        except BaseException:
            _kill_suspended(proc, job)
            raise
        _kill_suspended(proc, job)  # not assigned: fall back below
    return subprocess.Popen(command, **kwargs), None


def job_cpu_seconds(job):
    """Windows: user + kernel CPU seconds of every process the job ever held (running or already ended), from
    JobObjectBasicAccountingInformation (100 ns ticks; Total*, not ThisPeriod*). Read it before close_job. None when
    there is no job or the query fails: an unknown value is never reported as 0. Microsoft docs:
    QueryInformationJobObject, JOBOBJECT_BASIC_ACCOUNTING_INFORMATION."""
    if not job or os.name != 'nt':
        return None
    try:
        info = _BasicAccounting()
        if not _kernel32.QueryInformationJobObject(job, JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION_CLASS,
                                                   ctypes.byref(info), ctypes.sizeof(info), None):
            return None
        return (info.TotalUserTime + info.TotalKernelTime) / 1e7
    except Exception:  # noqa: BLE001 - a measurement failure never fails a run
        return None


def job_peak_memory_bytes(job):
    """Windows: the peak memory of the whole job (PeakJobMemoryUsed) in bytes, from
    JobObjectExtendedLimitInformation; no memory limit has to be set to read it. Read it before close_job. It counts
    committed memory, not only memory in use: pages committed and never touched are included, and the peak of a process
    that already ended is kept (both observed by the probe in tests/test_orion_run_memory.py, not promised by the
    documentation). None when there is no job, the query fails or the value is 0 (a job that ran a process cannot
    have used nothing)."""
    if not job or os.name != 'nt':
        return None
    try:
        info = _ExtendedLimits()
        if not _kernel32.QueryInformationJobObject(job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                                                   ctypes.byref(info), ctypes.sizeof(info), None):
            return None
        return info.PeakJobMemoryUsed or None
    except Exception:  # noqa: BLE001 - a measurement failure never fails a run
        return None


def close_job(job):
    """Closing the handle kills whatever is still in the job (KILL_ON_JOB_CLOSE): a test run leaves nothing behind."""
    if job:
        _kernel32.CloseHandle(job)


def kill_tree(proc, job=None):
    if job:
        _kernel32.TerminateJobObject(job, 1)
    elif os.name == 'nt':
        subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)], capture_output=True)
    else:
        import signal
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
    proc.communicate()


def posix_group_kwargs(low, version=None):
    """Popen options that put the job in its own process group, so killpg reaches the whole tree. A low priority job
    uses process_group=0 (Python 3.11+) and not a new session: on Linux all jobs then share one autogroup (one CPU
    share instead of one each); nice only orders them inside it. Otherwise (or before 3.11) it is a session."""
    if low and (version or sys.version_info) >= (3, 11):
        return {'process_group': 0}
    return {'start_new_session': True}


def apply_priority(mode, nice=getattr(os, 'nice', None)):
    """Set LOW_PRIORITY for this run. POSIX: lower the orchestrator's own nice once; every job and test inherits it
    (a failure is a note, the run goes on at normal priority). Windows: the job and the creation flags do it (spawn)."""
    global LOW_PRIORITY, _niced
    LOW_PRIORITY = mode == 'low'
    if not LOW_PRIORITY or nice is None:
        return
    if _niced is None:  # once per process: nice adds up and cannot be undone
        try:
            nice(POSIX_NICE_INCREMENT)
            _niced = True
        except OSError as error:
            _niced = False
            note_once(f'could not lower the process priority ({error}); running at normal priority')
    LOW_PRIORITY = _niced


def resolve_priority(flag, settings):
    mode = flag if flag is not None else settings.get('mutate_priority', DEFAULT_PRIORITY)
    if mode not in PRIORITIES:
        raise UsageError(f'--priority (or mutate_priority) must be one of: {", ".join(PRIORITIES)}')
    return mode


def run_command(command, cwd, env, timeout, capture, stop=None):
    """Run a command; kill its whole process tree on timeout, or as soon as `stop` (a threading.Event) is set.
    Return (returncode or None on timeout or stop, output)."""
    kwargs = {'cwd': cwd, 'env': env, 'stdin': subprocess.DEVNULL, 'shell': isinstance(command, str),
              'stdout': subprocess.PIPE if capture else subprocess.DEVNULL,
              'stderr': subprocess.STDOUT if capture else subprocess.DEVNULL}
    if os.name != 'nt':
        kwargs.update(posix_group_kwargs(LOW_PRIORITY))
    proc, job = spawn(command, kwargs)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                out, _ = proc.communicate(timeout=max(0.0, min(POLL_S, deadline - time.monotonic())))
                return proc.returncode, (out or b'').decode('utf-8', 'replace')
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline or (stop is not None and stop.is_set()):
                    kill_tree(proc, job)
                    return None, ''
    except BaseException:  # Ctrl-C or any error in this thread: never leave the test run behind
        kill_tree(proc, job)
        raise
    finally:
        close_job(job)


def build_command(test_command, targets):
    if test_command:
        return test_command
    return [sys.executable, '-m', 'pytest', '-x', '-q', '-p', 'no:cacheprovider', *targets]


# ---------------------------------------------------------------------------------------------- main

def read_settings(root):
    try:
        data = json.loads((root / SETTINGS).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def parse_args(argv):
    parser = argparse.ArgumentParser(prog='orion-mutate', description='Mutation testing of the lines changed since a '
                                     'git ref: Python (built in), C# (Stryker.NET), JavaScript/TypeScript (StrykerJS).')
    parser.add_argument('--base', required=True, help='git ref to diff against (e.g. refs/rounds/stage-r1)')
    parser.add_argument('--per-line', type=int, default=None, help='max mutants per line (default 2, or '
                        '`mutants_per_line` in .claude/orion.json)')
    parser.add_argument('--max-mutants', type=int, default=None, help='total cap of mutants in this review (default 30, '
                        'or `mutate_max` in .claude/orion.json); the rest is reported as skipped')
    parser.add_argument('--jobs', type=int, default=None, help='mutants tested at the same time; each job is one full copy of '
                        'the project on disk (default: half the logical processors (threads), at least 1, or `mutate_jobs` in .claude/orion.json). '
                        'Use --jobs 1 when the tests share outside state (a fixed port, a file, a database) or have their own '
                        'time limits (pytest-timeout, timing asserts): only timeouts are re-run alone, other failures under load count as killed')
    parser.add_argument('--timeout-factor', type=float, default=DEFAULT_TIMEOUT_FACTOR,
                        help='mutant timeout = baseline seconds x factor (default 10)')
    parser.add_argument('--min-timeout', type=float, default=DEFAULT_MIN_TIMEOUT_S,
                        help='lower bound of the mutant timeout in seconds (default 10)')
    parser.add_argument('--priority', choices=PRIORITIES, default=None, help='CPU priority of the test runs (default low, '
                        'or `mutate_priority` in .claude/orion.json; the flag wins): low keeps the machine usable '
                        '(BELOW_NORMAL on Windows, nice +10 on POSIX); normal changes nothing. Disk I/O and memory '
                        'are not covered by it')
    parser.add_argument('--test-command', default=None, help='command run in the copy; exit 0 = tests pass')
    parser.add_argument('--json', dest='json_out', default=None, help='also write the result as JSON')
    parser.add_argument('--workdir', default=None, help='existing folder that holds the disposable copy (default: the '
                        'system temp folder, or `mutate_workdir` in .claude/orion.json); must be outside the project')
    parser.add_argument('--engine-timeout', type=float, default=stryker.DEFAULT_ENGINE_TIMEOUT_S,
                        help='C# and JavaScript/TypeScript only: seconds one Stryker run may take before it is killed '
                        f'with its process tree (default {stryker.DEFAULT_ENGINE_TIMEOUT_S})')
    parser.add_argument('--paths', nargs='+', default=None, help='only files matching these globs')
    parser.add_argument('--wait-max', type=float, default=heavy_run.DEFAULT_WAIT_MAX_MIN, metavar='MINUTES',
                        help='minutes to wait for the machine-wide heavy-run lock (default '
                        f'{heavy_run.DEFAULT_WAIT_MAX_MIN:g}; 0 = do not wait); exit 75 when it is not free in time')
    return parser.parse_args(argv)


def main(argv=None):
    try:
        sys.stdout.reconfigure(line_buffering=True)  # notes and problems keep their order when output is piped
    except (AttributeError, ValueError):
        pass
    args = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        return run(args)
    except UsageError as error:
        print(f'orion-mutate: {error}', file=sys.stderr)
        return 2


def run(args):
    started = time.monotonic()
    root = project_root(Path.cwd())
    settings = read_settings(root)
    per_line = args.per_line if args.per_line is not None else settings.get('mutants_per_line', DEFAULT_PER_LINE)
    if not isinstance(per_line, int) or isinstance(per_line, bool) or not 1 <= per_line <= 50:
        raise UsageError('mutants per line must be an integer from 1 to 50')
    max_mutants = args.max_mutants if args.max_mutants is not None else settings.get('mutate_max', DEFAULT_MAX_MUTANTS)
    if not isinstance(max_mutants, int) or isinstance(max_mutants, bool) or max_mutants < 1:
        raise UsageError('--max-mutants (or mutate_max) must be an integer of at least 1')
    default_jobs = max(1, (os.cpu_count() or 1) // 2)  # half: the machine stays usable (2026-11-27: CPUs - 1 froze a workstation)
    jobs = args.jobs if args.jobs is not None else settings.get('mutate_jobs', default_jobs)
    if not isinstance(jobs, int) or isinstance(jobs, bool) or not 1 <= jobs <= MAX_JOBS:
        raise UsageError(f'--jobs (or mutate_jobs) must be an integer from 1 to {MAX_JOBS}')
    priority = resolve_priority(args.priority, settings)
    if args.json_out and os.path.lexists(args.json_out):
        raise UsageError('--json: the file already exists; it is never overwritten')
    if args.timeout_factor <= 0 or args.min_timeout <= 0 or args.engine_timeout <= 0:
        raise UsageError('--timeout-factor, --min-timeout and --engine-timeout must be positive')
    apply_priority(priority)
    changed = changed_lines(root, args.base)
    unsupported = sorted({Path(rel).suffix for rel in changed if Path(rel).suffix in OTHER_CODE_SUFFIXES})
    if unsupported:
        print(f'orion-mutate: language not supported for {", ".join(unsupported)} files; only Python, C# and '
              'JavaScript/TypeScript are mutated. Use the project\'s own mutation tool for those.')
    files = tracked_files(root)
    engines = stryker.select(changed, (lambda rel: any(fnmatch.fnmatch(rel, g) for g in args.paths))
                             if args.paths else None)
    engines, dropped = stryker.plan_engines(root, files, engines) if engines else ({}, 0)
    args.skipped = dropped
    if not engines:
        return run_python(args, root, settings, changed, files, per_line, max_mutants, jobs, started)
    args.collect = []
    code = 0
    if any(rel.endswith('.py') and not is_test_path(rel) for rel in changed):
        print('orion-mutate: [python]')
        code = run_python(args, root, settings, changed, files, per_line, max_mutants, jobs, started)
    other_code, collected = stryker.run_engines(sys.modules[__name__], args, root, files, engines, per_line,
                                                max_mutants, jobs)
    args.collect.extend(collected)
    write_combined(args, started)
    return max(code, other_code)


def run_python(args, root, settings, changed, files, per_line, max_mutants, jobs, started):
    mutants, notes = [], []
    for rel, lines in sorted(changed.items()):
        if not rel.endswith('.py') or is_test_path(rel):
            continue
        if args.paths and not any(fnmatch.fnmatch(rel, glob) for glob in args.paths):
            continue
        path = root / rel
        if is_link(path) or not path.is_file():
            continue
        found, note = mutants_for(rel, path.read_bytes(), lines, per_line)
        mutants.extend(found)
        if note:
            notes.append(note)
    for note in notes:
        print(f'orion-mutate: {note}')
    if not mutants:
        print('orion-mutate: no Python line changed since the base offers a mutation.')
        return finish(args, [], started, [])
    mutants, skipped = cap_mutants(mutants, max_mutants)
    if skipped:
        print(f'orion-mutate: capped at {max_mutants} mutants, {skipped} candidates skipped by the cap; '
              f'--max-mutants {max_mutants + skipped} runs them all (in a review, only when the orchestrator asks).')
    args.skipped = skipped + getattr(args, 'skipped', 0)
    base = args.workdir or settings.get('mutate_workdir')
    if base is not None and not isinstance(base, str):
        raise UsageError('mutate_workdir in .claude/orion.json must be a string')
    copies, held = [], {}

    def new_copy():
        """Create and register one disposable copy; every registered copy is removed, whatever happens."""
        work, held['base'] = create_work(root, base)
        copies.append(work)
        return work

    try:
        return execute(args, root, files, mutants, new_copy, min(jobs, len(mutants)), started)
    finally:
        for work in copies:
            remove_work(work, root, held['base'])


def test_environment(work, root, rels):
    """The environment of the test runs in one copy: its sources first on the import path."""
    roots = []
    for rel in rels:
        roots.extend(r for r in module_layout(work, rel)[0] if r not in roots)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    env['PYTHONPATH'] = os.pathsep.join(import_path(work, root, os.environ.get('PYTHONPATH', ''), roots))
    return env


def resolution_failure(work, rels, env):
    """Layer 1, before ANY test runs: every module to mutate must resolve inside the copy in the test environment.
    Return True (after saying why) when it does not."""
    problems = resolution_problems(work, rels, env)
    if problems:
        print('orion-mutate: the tests would import the project, not the copy; nothing was run.\n  '
              + '\n  '.join(problems) + '\n  How to fix: uninstall the editable install of the project (or install '
              'the copy\'s sources first on the path), or pass --test-command that sets the import path.',
              file=sys.stderr)
    return bool(problems)


def execute(args, root, files, mutants, new_copy, jobs, started):
    work = new_copy()
    copy_tree(root, files, work)
    rels = sorted({m.rel for m in mutants})
    env = test_environment(work, root, rels)
    if resolution_failure(work, rels, env):
        return 2
    watched = project_state(root)  # layer 3: a tripwire that makes any residual leak loud
    plans = {}  # relative file -> (command, timeout)
    baselines = {}  # command key -> (command, timeout)
    for rel in rels:
        if args.test_command:
            targets = []
        else:
            targets = test_files_for(root, files, Path(rel).stem if Path(rel).stem != '__init__'
                                     else Path(rel).parent.name) or fallback_tests(root)
        command = build_command(args.test_command, targets)
        key = command if isinstance(command, str) else tuple(command)
        if not canary_is_red(work, rel, command, env):  # layer 2: the copy's module really is the one imported
            tripped(root, watched, f'the canary run of {rel}')  # name any file the tests wrote into the project
            print(f'orion-mutate: the tests import the project, not the copy: breaking {rel} on purpose in the copy '
                  'did not make the tests load the broken copy (or they never import it). Mutants would be '
                  'meaningless; stopped. Check editable installs (.pth) and PYTHONPATH, or pass --test-command.',
                  file=sys.stderr)
            return 2
        if tripped(root, watched, f'the canary run of {rel}'):
            return 2
        if key not in baselines:
            t0 = time.monotonic()
            code, output = run_command(command, work, env, BASELINE_TIMEOUT_S, capture=True)
            if tripped(root, watched, f'the baseline run of {rel}'):
                return 2
            if code != 0:
                tail = '\n'.join(output.strip().splitlines()[-15:]) if code is not None else 'baseline timed out'
                print(f'orion-mutate: the baseline is not green (tests of {rel}); fix it first. '
                      f'Last output:\n{tail}', file=sys.stderr)
                return 1
            baselines[key] = (command, max(args.min_timeout, (time.monotonic() - t0) * args.timeout_factor))
        plans[rel] = baselines[key]
    originals = {rel: (work / rel).read_bytes() for rel in plans}
    slots = [(work, env)]
    for _ in range(jobs - 1):  # one more copy per extra job, created and checked like the first one
        extra = new_copy()
        copy_tree(work, files, extra)  # from the first copy, never from the live project: an edit after the baseline
        # cannot reach a job (the tripwire still reports it)
        extra_env = test_environment(extra, root, rels)
        if resolution_failure(extra, rels, extra_env):
            return 2
        slots.append((extra, extra_env))
    args.rechecked = run_mutants(mutants, slots, plans, originals)
    if args.rechecked:
        print(f'orion-mutate: {args.rechecked} mutants timed out under load; each was re-checked alone and counted '
              'by that run.')
    if tripped(root, watched, 'the mutant runs'):
        return 2
    return finish(args, mutants, started, [])


def mutant_worker(pending, work, env, plans, originals, stop):
    """Test mutants from the shared queue in this worker's own copy until the queue is empty or `stop` is set;
    each mutant is written, tested and restored. Any error stops the other workers and is re-raised."""
    try:
        while not stop.is_set():
            try:
                mutant = pending.get_nowait()
            except queue.Empty:
                return
            command, timeout = plans[mutant.rel]
            target = work / mutant.rel
            target.write_bytes(apply(originals[mutant.rel], mutant))
            try:
                code, _ = run_command(command, work, env, timeout, capture=False, stop=stop)
            finally:
                target.write_bytes(originals[mutant.rel])
            if not stop.is_set():
                mutant.status = 'timeout' if code is None else 'killed' if code != 0 else 'survived'
    except BaseException:
        stop.set()
        raise


def run_mutants(mutants, slots, plans, originals):
    """Run every mutant, one worker per (copy, environment) slot; with one slot the worker runs in the calling
    thread, with several each runs in its own thread. An error or Ctrl-C stops all workers (their test runs are
    killed) before it is re-raised. The timeout was measured on one unloaded baseline run, so under parallel load a
    survivor can time out: after the parallel phase every timed-out mutant is run again alone, one at a time, in the
    first copy, and only that run counts. Return how many mutants were re-checked."""
    pending, stop = queue.Queue(), threading.Event()
    for mutant in mutants:
        pending.put(mutant)
    if len(slots) == 1:
        work, env = slots[0]
        mutant_worker(pending, work, env, plans, originals, stop)
        return 0
    pool = ThreadPoolExecutor(max_workers=len(slots))
    try:
        waiting = {pool.submit(mutant_worker, pending, work, env, plans, originals, stop) for work, env in slots}
        while waiting:
            done, waiting = wait(waiting, timeout=POLL_S, return_when=FIRST_EXCEPTION)
            for future in done:
                future.result()
    finally:
        stop.set()
        pool.shutdown(wait=True)
    timed_out = [m for m in mutants if m.status == 'timeout']
    again = queue.Queue()
    for mutant in timed_out:
        again.put(mutant)
    work, env = slots[0]
    mutant_worker(again, work, env, plans, originals, threading.Event())
    return len(timed_out)


CANARY_EXIT = 99
CANARY_MARKER = '.orion-canary-hit'
IMPORT_SCAN_DEPTH = 6
PROBE = """
import importlib.machinery, importlib.util, json, sys
out = {}
for name in json.loads(sys.argv[1]):
    parts = name.split('.')
    try:
        spec = importlib.util.find_spec(parts[0])
        for i in range(1, len(parts)):
            if spec is None or not spec.submodule_search_locations:
                spec = None
                break
            spec = importlib.machinery.PathFinder.find_spec('.'.join(parts[:i + 1]),
                                                            list(spec.submodule_search_locations))
    except Exception as error:
        out[name] = 'error: %r' % (error,)
        continue
    if spec is None:
        out[name] = None
    elif spec.origin and spec.has_location:
        out[name] = [spec.origin]
    else:
        out[name] = list(spec.submodule_search_locations or [])
print(json.dumps(out))
"""


def module_layout(work, rel):
    """Where the module is imported from: ([import roots], [dotted names it can be imported as]).
    The package root is found by walking up while `__init__.py` exists; every `src` ancestor adds a name too."""
    path = work / rel
    top = path.parent
    while top != work and (top / '__init__.py').is_file():
        top = top.parent
    roots, names = [str(top)], []
    anchors = [top] + [a for a in path.parents if a.name == 'src' and work in a.parents]
    for anchor in anchors:
        parts = list(path.relative_to(anchor).with_suffix('').parts)
        if parts and parts[-1] == '__init__':
            parts.pop()
        name = '.'.join(parts)
        if name and name not in names:
            names.append(name)
        if anchor != top and str(anchor) not in roots:
            roots.append(str(anchor))
    return roots, names


def import_path(work, root, inherited, roots=()):
    """PYTHONPATH of the test runs: the package root of every module to mutate, every `src` folder of the copy and
    the copy itself first, then the inherited entries, minus those that point into the project (they would make
    the tests import the real project)."""
    sources = []
    for folder, dirs, _ in os.walk(work):
        depth = os.path.relpath(folder, work).count(os.sep)
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not is_link(os.path.join(folder, d))
                   and depth < IMPORT_SCAN_DEPTH]
        if os.path.basename(folder) == 'src':
            sources.append(folder)
    kept = [entry for entry in inherited.split(os.pathsep) if entry and not inside(entry, root)]
    ordered = []
    for entry in [*roots, *sources, str(work), *kept]:
        if entry not in ordered:
            ordered.append(entry)
    return ordered


def resolution_problems(work, rels, env):
    """Ask the interpreter the tests will use, in their environment and from the copy, where each module to mutate
    (and its top-level package) would be imported from. Nothing of the project is imported or run: the probe only
    looks the names up. Return one line per origin that is not provably inside the copy."""
    names = []
    for rel in rels:
        for name in module_layout(work, rel)[1]:
            for candidate in (name, name.split('.')[0]):
                if candidate not in names:
                    names.append(candidate)
    done = subprocess.run([sys.executable, '-c', PROBE, json.dumps(names)], cwd=work, env=env, capture_output=True,
                          text=True, timeout=120)
    try:
        found = json.loads(done.stdout)
    except ValueError:
        return [f'could not check where modules resolve (probe failed: {done.stderr.strip()[-200:]})']
    problems = []
    for name, origins in found.items():
        if isinstance(origins, str):
            problems.append(f'{name}: {origins}')
        elif origins is not None:  # None: not importable by that name, so the project cannot be imported as it either
            outside = [o for o in origins if not inside(o, work, on_error=False)]
            if outside or not origins:
                problems.append(f'{name} resolves to {", ".join(outside) or "no location"}, outside the copy')
    return problems


def project_state(root):
    """{relative path: (size, mtime_ns)} of every file of the project (links are not followed)."""
    state = {}

    def walk(folder, prefix):
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name in SKIP_DIRS or entry.is_symlink() or is_link(entry.path):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    walk(entry.path, f'{prefix}{entry.name}/')
                else:
                    info = entry.stat(follow_symlinks=False)
                    state[f'{prefix}{entry.name}'] = (info.st_size, info.st_mtime_ns)

    walk(str(root), '')
    return state


def tripped(root, watched, when):
    """Compare the project with the state before the first test run; if anything differs, say so and stop."""
    now = project_state(root)
    changed = sorted(name for name in watched.keys() | now.keys() if watched.get(name) != now.get(name))
    if not changed:
        return False
    shown = ', '.join(changed[:10]) + (f' and {len(changed) - 10} more' if len(changed) > 10 else '')
    print(f'orion-mutate: the project changed during {when}: {shown}. The tests are writing into the project '
          'instead of the copy; stopped.', file=sys.stderr)
    return True


def canary_insert_line(source):
    """Index (0-based) of the first line where code may start: after the module docstring and every
    `from __future__` import, which Python requires to come first. 0 when there are none; None when the source
    does not parse."""
    try:
        body = ast.parse(source).body
    except (SyntaxError, ValueError):
        return None
    end = 0
    for position, node in enumerate(body):
        is_doc = (position == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                  and isinstance(node.value.value, str))
        is_future = isinstance(node, ast.ImportFrom) and node.module == '__future__' and node.level == 0
        if not (is_doc or is_future):
            break
        end = node.end_lineno
    return end


def with_canary(original, marker):
    """The module source with the canary at the top, so it runs before any code that can exit (a script ending
    in `sys.exit(main())`, run by the tests as a subprocess, would never reach a canary placed at the end).
    Falls back to the end of the file when the source does not parse."""
    line = (f'import os as _orion_os; open({str(marker)!r}, "w").close(); _orion_os._exit({CANARY_EXIT})\n').encode()
    bom = codecs.BOM_UTF8 if original.startswith(codecs.BOM_UTF8) else b''  # must stay the first bytes
    body = original[len(bom):]
    lines = body.splitlines(keepends=True)
    index = canary_insert_line(body)
    if index is None:
        return original + b'\n' + line
    if index == 0:  # no docstring or future import: stay behind the shebang and the encoding declaration (PEP 263)
        while index < len(lines) and (not lines[index].strip() or lines[index].lstrip().startswith(b'#')):
            index += 1
    if index and not lines[index - 1].endswith((b'\n', b'\r')):
        lines[index - 1] += b'\n'
    return bom + b''.join(lines[:index]) + line + b''.join(lines[index:])


def canary_is_red(work, rel, command, env):
    """Break the module on purpose: when imported from the copy it records a marker file and exits with
    CANARY_EXIT at once (os._exit: nothing can swallow it). The tests must hit it. The marker proves the copy's
    module, not the project's, was loaded; a test run that fails for another reason leaves no marker."""
    target = work / rel
    marker = work / CANARY_MARKER
    original = target.read_bytes()
    try:
        target.write_bytes(with_canary(original, marker))
        code, _ = run_command(command, work, env, BASELINE_TIMEOUT_S, capture=False)
        return marker.exists() and code is not None and code != 0
    finally:
        target.write_bytes(original)
        try:
            marker.unlink()
        except OSError:
            pass


def make_link(source, target):
    """Link a folder into a disposable copy: a junction on Windows (no privilege needed), else a symlink."""
    if os.name == 'nt':
        done = subprocess.run(['cmd', '/c', 'mklink', '/J', str(target), str(source)], capture_output=True)
        if done.returncode != 0:
            raise UsageError(f'could not link {source} into the copy: ' + done.stdout.decode('utf-8', 'replace').strip())
    else:
        os.symlink(source, target, target_is_directory=True)


def write_combined(args, started):
    """--json with several languages: the totals, plus each language's own result under `languages`."""
    if not args.json_out:
        return
    parts = dict(args.collect)
    data = {key: sum(part.get(key, 0) for part in parts.values()) for key in ('mutants', 'killed', 'survived', 'timeout')}
    data['skipped_lines'] = sum(part.get('skipped_lines', 0) + part.get('skipped_by_cap', 0) for part in parts.values())
    data['not_counted'] = {}
    for part in parts.values():
        for status, count in (part.get('not_counted') or {}).items():
            data['not_counted'][status] = data['not_counted'].get(status, 0) + count
    data.update(seconds=round(time.monotonic() - started, 1), languages=parts)
    Path(args.json_out).write_text(json.dumps(data, indent=2), encoding='utf-8')


def finish(args, mutants, started, notes):
    mutants = sorted(mutants, key=Mutant.sort_key)
    killed = sum(m.status in ('killed', 'timeout') for m in mutants)
    survived = [m for m in mutants if m.status == 'survived']
    timeouts = sum(m.status == 'timeout' for m in mutants)
    seconds = time.monotonic() - started
    print(f'mutants={len(mutants)} killed={killed} survived={len(survived)} timeout={timeouts} seconds={seconds:.1f}')
    for mutant in survived:
        print(mutant.label())
    if args.json_out or getattr(args, 'collect', None) is not None:
        data = {'mutants': len(mutants), 'killed': killed, 'survived': len(survived), 'timeout': timeouts,
                'seconds': round(seconds, 1), 'skipped_by_cap': getattr(args, 'skipped', 0),
                'rechecked': getattr(args, 'rechecked', 0),
                'details': [{'file': m.rel, 'line': m.line, 'column': m.column, 'operator': m.operator, 'before': snippet(m.before),
                             'after': snippet(m.after), 'status': m.status} for m in mutants]}
        if getattr(args, 'collect', None) is not None:
            args.collect.append(('python', data))
        else:
            Path(args.json_out).write_text(json.dumps(data, indent=2), encoding='utf-8')
    return 0


def main_locked(argv=None):
    """The command line entry: hold the machine-wide heavy-run lock (shared with orion-run) for the whole run, so a
    mutation run never overlaps another heavy run. main() itself takes no lock, so tests can call it freely."""
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parse_args(argv)  # a bad command line exits here, before any waiting
    if not args.wait_max >= 0:
        print('orion-mutate: --wait-max must be a number of minutes, 0 or more.', file=sys.stderr)
        return 2
    label = 'orion-mutate'
    try:
        with heavy_run.heavy_lock(label, heavy_run.sanitize(' '.join([label, *argv])), args.wait_max * 60,
                                   tool='orion-mutate'):
            return main(argv)
    except heavy_run.LockTimeout as error:
        print(error, file=sys.stderr)
        return heavy_run.EXIT_BUSY
    except heavy_run.LockError as error:
        print(f'orion-mutate: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main_locked())
