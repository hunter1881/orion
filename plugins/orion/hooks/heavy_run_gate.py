"""PreToolUse gate on Bash and PowerShell: a heavy run goes through `orion-run`, the machine-wide lock.

Why (decision 2026-11-28): three agents ran browser test sets at the same time at normal priority and froze the machine.
The rule "one heavy run at a time" (skill `risk-levels`, Which tests to run) was text only. `orion-run [--label T]
[--wait-max MIN] -- <command>` waits its turn and runs the command at low priority; this hook makes the plain launch
impossible to do by accident.

What it denies (JSON with permissionDecision "deny", exit 0; the reason carries the exact replacement):
  G1  a test runner or a project heavy command in command position of any segment, not through orion-run. Runners:
      pytest (also `python -m pytest`, `uv run [--] pytest`, `poetry run`, ...), `python -m unittest` (also `python -Im pytest`: a cluster of flags ending in `m`), tox, nox, `hatch test`,
      `deno test`, `npm it` / `npm install-test`,
      `coverage run -m <runner>`, `dotnet test`, vitest, jest, karma, `npm|pnpm|yarn test` (and `run test*`),
      `yarn|pnpm|bun <runner>` (`yarn jest`, `pnpm vitest run`), `ng test`, `playwright test`, stryker (also
      `dotnet stryker`), reached through npx / pnpm exec / uvx / yarn workspace / xargs / env assignments / time /
      cd x && ... ; in PowerShell also after `$x = ` and inside script blocks (`Measure-Command { ... }`, try/catch/finally,
      `& { ... }`, `ForEach-Object { ... }`), because `{` and `}` split segments there.
      The reason repeats the whole command with `orion-run -- ` inserted at the program word of each launching segment
      (env assignments, `cd` and pipes stay as they were).
  G4  for the `software-engineer` agent: a full suite (a runner with no test target, or a path listed in `heavy_tests`;
      tox and nox always count as full), even through orion-run, with any of its options (the wrapped command is
      everything after the first `--`): the orchestrator runs those. A positional argument counts as a test target only when it
      looks like one (a path separator, `.py`, `::`, a project, solution or test-file extension, a test folder or file
      name, or an existing path relative to the hook's cwd); for vitest, jest and playwright any positional is a file
      filter. Options known to take a value (split_task_gate.VALUED_OPTION) never make their value a target, and
      `--ignore` / `--deselect` narrow a run without making it less than a full suite.
It passes (G2, G3): mentions (quotes, echo, grep, cat, commit messages, comments, heredoc bodies), `--collect-only`,
`--version`, `--help`, `pip install pytest`, `uv add pytest`, file names containing "pytest", and anything through
`orion-run` (bare name, `orion-run.cmd`, or a path ending in /orion-run or \\orion-run).

Configuration (.claude/orion.json in CLAUDE_PROJECT_DIR or cwd):
  "heavy_run_gate": false        turns the gate off for the project (G5)
  "heavy_commands": [regex, ...] extra heavy commands, searched in the command text from command position on; an invalid
                                 regex is skipped and a note goes to additionalContext; programs that only show text
                                 (echo, grep, cat, git, ...) are never matched
  "heavy_tests": [fragment, ...] shared with split_task_gate; a path containing one makes a run "full" for workers

Limits (documented, not hidden): the command is split into segments by a small tokenizer (quotes, && || ; | & newline,
parentheses, backticks, comments, heredocs, "$(...)" substitutions; for PowerShell the backtick is an escape and a
backtick at the end of a line continues it). A launch nested in `bash -c "..."`, `pwsh -Command "..."`, `eval`, a
variable program or an alias is NOT seen; neither is `$x=cmd` written without a space, and a PowerShell script block
written as a bare argument of a mention (`Write-Host {pytest}`) is read as code. A PowerShell word followed by a separate
`=` (`jest = '^29'` inside `@{ ... }`) is a hashtable entry or assignment, never a launch. Not seen, on purpose (cover
project commands with `heavy_commands`): make, just, Invoke-Expression / iex, `$x =pytest`, `[string]$x = pytest`,
`$a, $b = pytest`, `${x} = pytest`, `pwsh -Command "..."`, `cmd /c ...`. tox -l / -a, tox list|l|config|c and nox -l / --list-sessions only list (read before the first `--` only:
`tox -e py311 -- -l` is a real run). `hatch run test[:x]` and `deno task test[:x]` count as test scripts. The aim is to stop an agent's mistake, not a person working around it.

Fail open: malformed input, an unreadable config or any internal error exits 0 with no output, like the other gates.
Python 3.9+, standard library only.
"""
import json
import os
import re
import sys
from pathlib import Path
from typing import AbstractSet

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the launcher runs with -I: sibling modules are not on the path
import split_task_gate  # noqa: E402  (config location, heavy_tests and the full-suite test are shared with it)

GATED_TOOLS = {'Bash', 'PowerShell'}
WORKER = 'software-engineer'
ORION_RUN = 'orion-run'
SAFE_FLAGS = {'--collect-only', '--co', '--version', '--help', '-h', '--list-tests', '--fixtures', '--markers', '--list',
              '--listenvs', '--listenvs-all'}
ENV_ASSIGN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
PYTHON = re.compile(r'^(?:python|pythonw|py|pypy)\d*(?:\.\d+)*$')
VARIABLE_PROGRAM = re.compile(r'^\$(?:\{[^{}$]+\}|[A-Za-z_][\w:.]*)$')  # `$PY`, `${PY}`, `$env:PY` as the program word
LOOP_KEYWORDS = {'for', 'foreach', 'select', 'case'}  # `for f in <words>`, `case <word> in`: the words are data, not a command
DURATION = re.compile(r'^\d+(?:\.\d+)?[smhd]?$')
FLOW = {'then', 'do', 'else', 'elif', 'if', 'while', 'until', '!', '{', 'nohup', 'exec', 'command', 'call', 'builtin',
        '&'}
TIME_OPTIONS = {'-f', '--format', '-o', '--output'}
XARGS_OPTIONS = {'-I', '-n', '-P', '-L', '-d', '-E', '-s', '-a', '--delimiter', '--max-args', '--max-procs', '--arg-file',
                 '--max-lines', '--max-chars', '--eof', '--replace'}
HEREDOC = re.compile(r'<<-?[ \t]*([\'"]?)([^\s\'"<>|&;()]+)\1')
# G4: what a positional argument must look like to count as a test target (anything else is an option value or a name)
TARGET_SUFFIXES = ('.py', '.csproj', '.fsproj', '.vbproj', '.sln', '.slnx', '.slnf', '.dll', '.ts', '.tsx', '.js', '.jsx',
                   '.mjs', '.cjs', '.mts', '.cts')
TARGET_NAMES = {'.', '..', '...', 'test', 'tests', '__tests__', 'spec', 'specs', 'e2e'}
TARGET_NAME = re.compile(r'^test_|_tests?$|[.-]tests?$', re.I)
PATTERN_RUNNERS = {'vitest', 'jest', 'playwright test', 'unittest'}  # their positionals are file filters
ALWAYS_FULL_RUNNERS = {'tox', 'nox'}  # an environment or session runs the whole suite: kept conservative for workers
REPLACEMENT_MAX = 2000
RUNNERS = {'pytest', 'py.test', 'vitest', 'jest', 'karma', 'stryker', 'dotnet-stryker', 'tox', 'nox'}
RUN_SUBCOMMANDS = {'vitest': {'run', 'watch'}, 'karma': {'start'}, 'stryker': {'run'}, 'dotnet-stryker': {'run'},
                   'unittest': {'discover'}}
MODULE_RUNNERS = {'pytest', 'unittest', 'tox', 'nox'}
LINT_PROGRAMS = {'ruff', 'pyright', 'mypy', 'black', 'isort', 'flake8', 'pylint', 'eslint', 'prettier', 'tsc'}  # never heavy
DIRECT_BINARIES = RUNNERS | {'playwright', 'ng'}  # `yarn jest`, `pnpm vitest run`, `bun vitest`: the package binary by name
COVERAGE_VALUED = {'--rcfile', '--include', '--omit', '--source', '--data-file', '--context', '--debug', '--concurrency'}
INFO_FLAGS_BY_RUNNER = {'tox': {'-l', '-a'}, 'nox': {'-l', '--list-sessions'}}  # never `-l` globally: pytest -l is --showlocals
INFO_SUBCOMMANDS = {'tox': {'list', 'l', 'config', 'c'}}  # tox 4 subcommands that only print
TEST_ALIASES = {'test', 't', 'tst', 'it', 'cit', 'install-test', 'install-ci-test'}  # npm test, npm it, npm install-test
PYTHON_MODULE_FLAG = re.compile(r'^-([BbdEiIOPqRsSuvx]*)m(.*)$')  # -m, -mpytest, -Im, -Impytest (flags without a value)
PS_ASSIGN_OPERATORS = {'=', '+=', '-=', '*=', '/=', '%=', '??='}
PS_ASSIGN_WORD = re.compile(r'^\$[\w:.]+(?:[+\-*/%]|\?\?)?=$')
PACKAGE_MANAGERS = {'npm', 'pnpm', 'yarn', 'bun'}
EXEC_WRAPPERS = {'npx', 'bunx', 'pnpx', 'uvx'}
RUN_WRAPPERS = {'uv', 'poetry', 'pdm', 'hatch', 'pipenv', 'pipx', 'rye'}
VALUED_WRAPPER_OPTIONS = {'--with', '--python', '-p', '--project', '--directory', '--package', '--extra', '--group',
                          '--env-file', '--with-requirements', '--prefix', '-C', '--cwd', '--filter', '-F',
                          '--workspace', '-w', '--call', '-c', '--index', '--cache-dir', '--config'}
MENTION_PROGRAMS = {'echo', 'printf', 'grep', 'egrep', 'fgrep', 'rg', 'ag', 'cat', 'head', 'tail', 'less', 'more', 'type',
                    'git', 'pip', 'pip3', 'ls', 'dir', 'find', 'sed', 'awk', 'wc', 'man', 'which', 'where', 'whereis',
                    'write-host', 'write-output', 'select-string', 'sls', 'findstr', 'get-content', 'gc', 'get-command',
                    'gci', 'get-childitem', 'test-path', 'rm', 'remove-item', 'cp', 'mv', 'copy-item', 'move-item',
                    'mkdir', 'touch', 'tee', 'sort', 'uniq', 'cut', 'tr', 'diff', 'gh', 'code', 'vim', 'nano', 'notepad',
                    # read-only file tools that never run project code
                    'cmp', 'file', 'stat', 'du', 'xxd', 'od', 'hexdump', 'strings', 'md5sum', 'sha1sum', 'sha256sum',
                    'realpath', 'dirname', 'basename', 'readlink', 'tree', 'iconv', 'dos2unix', 'unix2dos', 'git-lfs',
                    'get-item', 'get-filehash', 'resolve-path', 'split-path',
                    # change directory and environment only
                    'cd', 'pushd', 'popd', 'set-location', 'export', 'unset'}
PROGRAM_EXTENSIONS = ('.exe', '.cmd', '.bat', '.ps1', '.sh')
SEGMENT_TEXT_MAX = 300


class Token:
    __slots__ = ('text', 'start', 'end', 'quoted')

    def __init__(self, text, start, end, quoted):
        self.text, self.start, self.end, self.quoted = text, start, end, quoted


def skip_heredoc_bodies(cmd: str, i: int, heredocs: list) -> int:
    """Index after the bodies of the pending heredocs (consumed from `heredocs`), starting at line start `i`."""
    n = len(cmd)
    while heredocs:
        delimiter = heredocs.pop(0)
        while i < n:
            eol = cmd.find('\n', i)
            eol = n if eol < 0 else eol
            line = cmd[i:eol].strip()
            i = min(eol + 1, n)
            if line == delimiter:
                break
    return i


def skip_substitution(cmd: str, i: int) -> int:
    """Index after the `)` that closes a `$(` whose body starts at `i`. Quotes, nested parentheses and heredoc bodies
    (which may hold any quote) are skipped; len(cmd) when it is never closed."""
    depth, heredocs, n = 1, [], len(cmd)
    while i < n:
        c = cmd[i]
        if c == '\\':
            i += 2
            continue
        if c in '\'"':
            i += 1
            while i < n and cmd[i] != c:
                if c == '"' and cmd[i] == '\\':
                    i += 2
                elif c == '"' and cmd.startswith('$(', i):
                    i = skip_substitution(cmd, i + 2)
                else:
                    i += 1
            i += 1
            continue
        m = HEREDOC.match(cmd, i) if c == '<' and not cmd.startswith('<<<', i) else None
        if m:
            heredocs.append(m.group(2))
            i = m.end()
            continue
        if c == '\n' and heredocs:
            i = skip_heredoc_bodies(cmd, i + 1, heredocs)
            continue
        if c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def split_segments(cmd: str, powershell: bool = False) -> list:
    """Split a shell command into segments (lists of Token). Quotes make one token and hide separators; backslash is literal
    (Windows paths) except before a newline or an escaped quote inside double quotes. A `$(...)` inside double quotes is
    skipped whole (its heredoc bodies may hold any quote). With `powershell`, a backtick escapes the next character and a
    backtick at the end of a line continues it, instead of starting a bash command substitution."""
    segments, tokens = [], []
    buf, tok_start, quoted = [], None, False
    heredocs = []  # delimiters waiting for the next newline
    i, n = 0, len(cmd)

    def end_token(end):
        nonlocal buf, tok_start, quoted
        if tok_start is not None:
            tokens.append(Token(''.join(buf), tok_start, end, quoted))
        buf, tok_start, quoted = [], None, False

    def end_segment():
        nonlocal tokens
        if tokens:
            segments.append(tokens)
        tokens = []

    while i < n:
        c = cmd[i]
        if c in '\'"':
            if tok_start is None:
                tok_start = i
            quoted = True
            j = i + 1
            while j < n and cmd[j] != c:
                if c == '"' and cmd.startswith('$(', j):
                    end = skip_substitution(cmd, j + 2)
                    buf.append(cmd[j:end])
                    j = end
                    continue
                if c == '"' and j + 1 < n and ((cmd[j] == '\\' and cmd[j + 1] in '"\\') or (powershell and cmd[j] == '`')):
                    j += 1
                buf.append(cmd[j])
                j += 1
            i = j + 1
            continue
        if c == '\\' and i + 1 < n and cmd[i + 1] in '\r\n':  # line continuation
            i += 2 if cmd[i + 1] == '\n' or cmd[i + 2:i + 3] != '\n' else 3
            continue
        if c == '`' and powershell and i + 1 < n:  # PowerShell escape; a backtick before a newline continues the line
            if cmd[i + 1] in '\r\n':
                i += 2 if cmd[i + 1] == '\n' or cmd[i + 2:i + 3] != '\n' else 3
                continue
            if tok_start is None:
                tok_start = i
            buf.append(cmd[i + 1])
            i += 2
            continue
        if c == '#' and tok_start is None:  # comment to end of line
            while i < n and cmd[i] != '\n':
                i += 1
            continue
        if c in ' \t\r':
            end_token(i)
            i += 1
            continue
        if c == '<' and cmd[i:i + 2] == '<<' and cmd[i:i + 3] != '<<<':
            m = HEREDOC.match(cmd, i)
            if m:
                end_token(i)
                heredocs.append(m.group(2))
                i = m.end()
                continue
        if c == '\n':
            end_token(i)
            end_segment()
            i = skip_heredoc_bodies(cmd, i + 1, heredocs)
            continue
        if c in ';|`()' or (powershell and c in '{}'):  # a PowerShell script block holds commands of its own
            end_token(i)
            end_segment()
            i += 1
            while i < n and cmd[i] in '|':  # ||
                i += 1
            continue
        if c == '&':
            prev = cmd[i - 1] if i else ''
            nxt = cmd[i + 1] if i + 1 < n else ''
            if (prev and prev in '<>') or nxt == '>':  # 2>&1, &>file
                if tok_start is None:
                    tok_start = i
                buf.append(c)
                i += 1
                continue
            end_token(i)
            end_segment()
            i += 1
            while i < n and cmd[i] == '&':  # &&
                i += 1
            continue
        if tok_start is None:
            tok_start = i
        buf.append(c)
        i += 1
    end_token(n)
    end_segment()
    return segments


def drop_redirections(tokens: list) -> list:
    """Remove `> file`, `>file`, `2>&1`, `< file` tokens so they never count as arguments."""
    out, skip = [], False
    for t in tokens:
        if skip:
            skip = False
            continue
        m = None if t.quoted else re.match(r'^\d*[<>]+&?(.*)$', t.text)
        if m:
            skip = not m.group(1) and not t.text.endswith('&')
            continue
        out.append(t)
    return out


def base_name(word: str) -> str:
    """Program name of a command word: last path part (either slash), lower case, known extension removed."""
    name = word.replace('\\', '/').rsplit('/', 1)[-1].lower()
    for ext in PROGRAM_EXTENSIONS:
        if name.endswith(ext):
            return name[:-len(ext)]
    return name


def skip_options(words: list, i: int, valued: AbstractSet[str] = frozenset()) -> int:
    """Index of the first word at or after i that is not an option (a valued option takes the next word)."""
    while i < len(words) and words[i].startswith('-') and words[i] != '--':
        i += 2 if words[i] in valued else 1
    return i


def command_position(words: list) -> int:
    """Index of the program word after env assignments and transparent wrappers (time, env, nohup, timeout, nice ...)."""
    i = 0
    while i < len(words):
        w, lw = words[i], base_name(words[i])
        if ENV_ASSIGN.match(w):
            i += 1
        elif PS_ASSIGN_WORD.match(w):  # PowerShell `$out=` before the command
            i += 1
        elif w.startswith('$') and i + 1 < len(words) and words[i + 1] in PS_ASSIGN_OPERATORS:  # `$out = command`
            i += 2
        elif lw in FLOW:
            i += 1
        elif lw in ('env', 'sudo'):
            i = skip_options(words, i + 1, {'-u', '-C', '-g', '-h'})
        elif lw == 'timeout':
            i = skip_options(words, i + 1, {'-s', '-k', '--signal', '--kill-after'})
            i += 1 if i < len(words) and DURATION.match(words[i]) else 0
        elif lw == 'time':
            i = skip_options(words, i + 1, TIME_OPTIONS)
        elif lw == 'xargs':
            i = skip_options(words, i + 1, XARGS_OPTIONS)
        elif lw == 'nice':
            i = skip_options(words, i + 1, {'-n'})
        elif lw == 'start-process':
            i = skip_options(words, i + 1)
        else:
            break
    return i


class Launch:
    """A test runner launch: `name`, `args` after the runner (and its subcommand); `through` is True for orion-run, whose
    command words (after `--`) are `inner_words`."""

    def __init__(self, name, args, through=False, inner_words=None, lint=False):
        self.name, self.args, self.through, self.inner_words = name, args, through, inner_words or []
        self.lint = lint  # a lint, format or type-check program: reached through the same wrappers, never a heavy run


def resolve(words: list):
    """Launch for `words` starting at the program word, or None when it is not a test runner."""
    if not words:
        return None
    prog, rest = base_name(words[0]), words[1:]
    if prog == ORION_RUN:  # the wrapped command is everything after the first `--`, as orion_run.split_command reads it
        inner = rest[rest.index('--') + 1:] if '--' in rest else []
        return Launch(ORION_RUN, [], through=True, inner_words=inner[command_position(inner):])
    if prog in RUNNERS:
        return runner(prog, rest)
    if prog in LINT_PROGRAMS:
        return Launch(prog, rest, lint=True)
    if PYTHON.match(prog) or VARIABLE_PROGRAM.match(words[0]):  # a variable is judged like python only for `-m <module>`
        k = 0
        while k < len(rest):
            w = rest[k]
            flag = PYTHON_MODULE_FLAG.match(w)
            if flag and flag.group(2):
                return module_runner(flag.group(2), rest[k + 1:])
            if flag and k + 1 < len(rest):
                return module_runner(rest[k + 1], rest[k + 2:])
            if w in ('-c', '-') or not w.startswith('-'):
                return None
            k += 2 if w in ('-X', '-W') else 1
        return None
    if prog == 'coverage':
        return coverage_run(rest)
    if prog in ('hatch', 'deno'):
        i = skip_options(rest, 0)
        if rest[i:i + 1] == ['test']:
            return runner(prog + ' test', rest[i + 1:])
        script = {'hatch': 'run', 'deno': 'task'}[prog]  # hatch run test[:env], deno task test: a script named test*
        if rest[i:i + 1] == [script] and i + 1 < len(rest) and is_test_script(rest[i + 1]):
            return runner('%s %s %s' % (prog, script, rest[i + 1]), rest[i + 2:])
        if prog == 'deno':
            return None
    if prog == 'playwright':
        i = skip_options(rest, 0)
        return runner('playwright test', rest[i + 1:]) if rest[i:i + 1] == ['test'] else None
    if prog == 'ng':
        i = skip_options(rest, 0)
        return runner('ng test', rest[i + 1:]) if rest[i:i + 1] == ['test'] else None
    if prog == 'dotnet':
        i = skip_options(rest, 0)
        if rest[i:i + 1] in (['test'], ['stryker']):
            return runner('dotnet ' + rest[i], rest[i + 1:], subcommands=RUN_SUBCOMMANDS['stryker'])
        return None
    if prog in EXEC_WRAPPERS:
        i = skip_options(rest, 0, {'-p', '--package', '-c', '--call', '--with', '--from'})
        i += 1 if rest[i:i + 1] == ['--'] else 0
        return resolve(rest[i:]) if i < len(rest) else None
    if prog in PACKAGE_MANAGERS:
        return package_manager(prog, rest)
    if prog in RUN_WRAPPERS:
        i = skip_options(rest, 0, VALUED_WRAPPER_OPTIONS)
        if rest[i:i + 1] == ['tool'] and rest[i + 1:i + 2] == ['run']:  # uv tool run
            i += 1
        if rest[i:i + 1] == ['run']:
            i = skip_options(rest, i + 1, VALUED_WRAPPER_OPTIONS)
            i += 1 if rest[i:i + 1] == ['--'] else 0  # uv run -- pytest
            return resolve(rest[i:]) if i < len(rest) else None
    return None


def module_runner(name: str, args: list):
    """Launch for `python -m <name> <args>` when the module is a test runner (or coverage wrapping one), else None."""
    if name == 'coverage':
        return coverage_run(args)
    if name in LINT_PROGRAMS:
        return Launch(name, args, lint=True)
    return runner(name, args) if name in MODULE_RUNNERS else None


def coverage_run(args: list):
    """`coverage [options] run [options] -m <runner> ...` (also --module); `coverage run script.py` is not a runner."""
    i = skip_options(args, 0, COVERAGE_VALUED)
    if args[i:i + 1] != ['run']:
        return None
    i += 1
    while i < len(args) and args[i].startswith('-') and args[i] != '--':
        if args[i] in ('-m', '--module'):
            return module_runner(args[i + 1], args[i + 2:]) if i + 1 < len(args) else None
        i += 2 if args[i] in COVERAGE_VALUED else 1
    return None


def runner(name: str, args: list, subcommands=None):
    """A Launch unless the arguments only ask for information (--collect-only, --version, --help ...)."""
    own = args[:args.index('--')] if '--' in args else args  # after `--` the flags belong to the wrapped test runner
    if any(a in SAFE_FLAGS for a in args) or any(a in INFO_FLAGS_BY_RUNNER.get(name, ()) for a in own):
        return None
    if args and args[0] in INFO_SUBCOMMANDS.get(name, ()):
        return None
    subs = subcommands if subcommands is not None else RUN_SUBCOMMANDS.get(name, ())
    if args and args[0] in subs:
        args = args[1:]
    return Launch(name, args)


def is_test_script(word: str) -> bool:
    """`test` or a `test:<name>` script (`testdata:generate` is not a test run)."""
    return word == 'test' or word.startswith('test:')


def package_manager(prog: str, rest: list):
    i = skip_options(rest, 0, VALUED_WRAPPER_OPTIONS)
    if i >= len(rest):
        return None
    word, tail = rest[i], rest[i + 1:]
    if word in ('exec', 'dlx', 'x') and prog != 'bun':
        j = skip_options(tail, 0, VALUED_WRAPPER_OPTIONS)
        j += 1 if tail[j:j + 1] == ['--'] else 0
        return resolve(tail[j:]) if j < len(tail) else None
    if word == 'workspace' and prog == 'yarn':  # yarn workspace <name> <command>
        return package_manager(prog, tail[1:]) if len(tail) > 1 else None
    if word in TEST_ALIASES or (prog in ('pnpm', 'yarn') and is_test_script(word)):
        return runner(prog + ' ' + ('test' if word in TEST_ALIASES else word), tail)
    if word in ('run', 'run-script') and tail:
        j = skip_options(tail, 0, VALUED_WRAPPER_OPTIONS)
        if j < len(tail) and is_test_script(tail[j]):
            return runner('%s run %s' % (prog, tail[j]), tail[j + 1:])
        if j < len(tail) and base_name(tail[j]) in DIRECT_BINARIES:  # npm run vitest, yarn run jest
            return resolve(tail[j:])
    if prog in ('pnpm', 'yarn', 'bun') and base_name(word) in DIRECT_BINARIES:  # yarn jest, pnpm vitest run
        return resolve(rest[i:])
    return None


def compile_patterns(config: dict):
    """(compiled heavy_commands, notes for the entries that are not valid regexes)."""
    value = config.get('heavy_commands')
    patterns, notes = [], []
    if value is not None and not isinstance(value, list):
        notes.append('heavy_run_gate: heavy_commands was ignored: it must be a list of regex strings, not a %s. Fix it in '
                     '.claude/orion.json, for example "heavy_commands": ["make\\\\s+e2e"].' % type(value).__name__)
    for k, item in enumerate(value if isinstance(value, list) else []):
        try:
            if not isinstance(item, str) or not item:
                raise ValueError('not a non-empty string')
            patterns.append(re.compile(item))
        except (re.error, ValueError, RecursionError, OverflowError) as exc:
            notes.append('heavy_run_gate: heavy_commands entry %d was skipped (%s). Fix the regex in .claude/orion.json.'
                         % (k, str(exc)[:80]))
    return patterns, notes


def load_config(project_dir: Path) -> dict:
    try:
        data = json.loads((project_dir / split_task_gate.SETTINGS).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def looks_like_target(word: str, cwd) -> bool:
    """True when a positional argument looks like a test target rather than an option value or a name."""
    lower = word.lower()
    if '/' in word or '::' in word or lower in TARGET_NAMES or lower.endswith(TARGET_SUFFIXES) or TARGET_NAME.search(word):
        return True
    if cwd is None:
        return False
    try:
        return (cwd / word).exists()
    except (OSError, ValueError):
        return False


def is_full_suite(launch: Launch, fragments: list, cwd=None) -> bool:
    """A run with no test target (see looks_like_target), with only `.`, a top-level tests folder or a solution as targets,
    or with a path listed in heavy_tests. A filter option (-k, --filter, --lf ...) makes it a narrow run."""
    if launch.name in ALWAYS_FULL_RUNNERS:
        return True
    for arg in launch.args:
        normal = arg.replace('\\', '/').lower()
        if any(f.replace('\\', '/').lower() in normal for f in fragments):
            return True
    text = ' '.join(launch.args)
    if split_task_gate.FILTER_OPTION.search(text):
        return False
    words = [w.strip('\'"`').replace('\\', '/') for w in split_task_gate.VALUED_OPTION.sub(' ', text).split()]
    positional = [w for w in words if w and w != '--' and not w.startswith('-')]
    if launch.name not in PATTERN_RUNNERS:
        positional = [w for w in positional if looks_like_target(w, cwd)]
    return all(w.lower() in split_task_gate.FULL_TARGETS or w.lower().endswith('.sln') for w in positional)


def round_guard_inner(words: list):
    """Words of the command after the first `--` of `python [flags] round_guard.py red-green ...`, else None (no `--`: the
    caller keeps the text match). round_guard runs that command, so it is judged as if typed directly."""
    if not words or not PYTHON.match(base_name(words[0])):
        return None
    i = skip_options(words, 1, {'-X', '-W'})
    if i >= len(words) or base_name(words[i]) != 'round_guard.py':
        return None
    rest = words[i + 1:]
    if rest[:1] != ['red-green'] or '--' not in rest:
        return None
    inner = rest[rest.index('--') + 1:]
    inner = inner[command_position(inner):]
    return inner or None


def without_files(words: list) -> str:
    """The words as text without the files they name: a word with a slash or a file extension is dropped, except a path to a
    lint program, which keeps its bare name."""
    kept = [base_name(w) if base_name(w) in LINT_PROGRAMS else w for w in words]
    return ' '.join(w for w in kept if not (re.search(r'[/\\]', w) or re.fullmatch(r'.+\.\w+', w)))


def evaluate(words: list, patterns: list):
    """(launch or None, heavy command matched). `words` start at the program word."""
    inner = round_guard_inner(words)
    if inner is not None:
        return evaluate(inner, patterns)
    if words and (base_name(words[0]) in LOOP_KEYWORDS or (VARIABLE_PROGRAM.match(words[0]) and words[1:2] == ['in'])):
        return None, False  # `$f in <words>` is the head of a PowerShell foreach; the commands of the loop come after `do`/`;` as segments of their own and are judged there
    launch = resolve(words)
    if launch is not None:
        if launch.lint:  # the program and its options may still be named by heavy_commands, the files it is given may not
            text = without_files(words)
            return None, any(p.search(text) for p in patterns)
        return launch, False
    if words and base_name(words[0]) not in MENTION_PROGRAMS:
        text = ' '.join(words)
        return None, any(p.search(text) for p in patterns)
    return None, False


def replacement(command: str, starts: list) -> str:
    """The whole command with `orion-run -- ` inserted at each program-word offset in `starts`."""
    out = command
    for start in sorted(set(starts), reverse=True):
        out = out[:start] + ORION_RUN + ' -- ' + out[start:]
    if len(out) <= REPLACEMENT_MAX:
        return out
    return ('(the command is too long to repeat: put "orion-run -- " before the program word of each test launch, for '
            'example: %s)' % ' '.join(command[starts[0]:].split())[:SEGMENT_TEXT_MAX])


def inspect(command: str, patterns: list, fragments: list, worker: bool, cwd=None, powershell: bool = False):
    """(kind, text) for the command, else (None, None). Kind 'worker': a software-engineer asked for a full suite or a
    heavy command (even through orion-run); text is that segment. Kind 'lock': launches outside orion-run; text is the
    whole command with `orion-run -- ` inserted at the program word of each of them."""
    starts = []
    for tokens in split_segments(command, powershell):
        tokens = drop_redirections(tokens)
        words = [t.text for t in tokens]
        i = command_position(words)
        if i >= len(words):
            continue
        if i and tokens[i].quoted and (PS_ASSIGN_WORD.match(words[i - 1]) or words[i - 1] in PS_ASSIGN_OPERATORS):
            continue  # `$x = "pytest"` assigns a string, it does not run it
        if powershell and i + 1 < len(words) and words[i + 1] in PS_ASSIGN_OPERATORS:
            continue  # `jest = '^29'` inside `@{ ... }` is a hashtable entry, not a launch
        launch, heavy = evaluate(words[i:], patterns)
        text = ' '.join(command[tokens[i].start:tokens[-1].end].split())[:SEGMENT_TEXT_MAX]
        if launch is not None and launch.through:  # compliant, except a worker's full suite
            launch, heavy = evaluate(launch.inner_words, patterns) if launch.inner_words else (None, False)
            if worker and (heavy or (launch is not None and is_full_suite(launch, fragments, cwd))):
                return 'worker', text
            continue
        if launch is None and not heavy:
            continue
        if worker and (heavy or is_full_suite(launch, fragments, cwd)):
            return 'worker', text
        starts.append(tokens[i].start)
    return ('lock', replacement(command, starts)) if starts else (None, None)


REASON_LOCK = ('heavy_run_gate: this starts a heavy run outside the machine lock. Run instead: %s . It waits its turn (one '
               'heavy run at a time) and runs at low priority. Run long test commands in the background.')
REASON_WORKER = ('heavy_run_gate: a full test suite or heavy run (%s) belongs to the orchestrator, not to a software-engineer. '
                 'Run only your new tests and the touched area, for example: orion-run -- pytest <test file> -x ; report '
                 'the command and its duration.')


def deny(reason: str) -> None:
    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                             'permissionDecisionReason': reason}}))


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or '{}')
        tool_input = payload.get('tool_input') if isinstance(payload, dict) else None
        if not isinstance(tool_input, dict) or payload.get('tool_name') not in GATED_TOOLS:
            return 0
        command = tool_input.get('command')
        if not isinstance(command, str) or not command.strip():
            return 0
        cwd = payload.get('cwd')
        project_dir = Path(os.environ.get('CLAUDE_PROJECT_DIR') or (cwd if isinstance(cwd, str) else None) or '.')
        config = load_config(project_dir)
        if config.get('heavy_run_gate') is False:
            return 0
        patterns, notes = compile_patterns(config)
        fragments = split_task_gate.heavy_tests(project_dir)
        worker = str(payload.get('agent_type') or '').split(':')[-1] == WORKER
        cwd_path = Path(cwd) if isinstance(cwd, str) and cwd and Path(cwd).is_absolute() else None
        kind, text = inspect(command, patterns, fragments, worker, cwd_path, payload.get('tool_name') == 'PowerShell')
        if kind == 'lock':
            deny(REASON_LOCK % text)
        elif kind == 'worker':
            deny(REASON_WORKER % text)
        elif notes:
            print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': ' '.join(notes)}}))
    except Exception:  # a process gate must never break a session
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
