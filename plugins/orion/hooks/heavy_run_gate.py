"""PreToolUse gate on Bash and PowerShell: a heavy run goes through `orion-run`, the machine-wide lock.

Why (decision 2026-11-28): three agents ran browser test sets at the same time at normal priority and froze the machine.
The rule "one heavy run at a time" (skill `risk-levels`, Which tests to run) was text only. `orion-run [--label T]
[--wait-max MIN] -- <command>` waits its turn and runs the command at low priority; this hook makes the plain launch
impossible to do by accident.

What it denies (JSON with permissionDecision "deny", exit 0; the reason carries the exact replacement):
  G1  a test runner or a project heavy command in command position of any segment, not through orion-run. Runners:
      pytest (also `python -m pytest`, `uv run pytest`, `poetry run`, ...), `dotnet test`, vitest, jest, karma,
      `npm|pnpm|yarn test` (and `run test*`), `ng test`, `playwright test`, stryker (also `dotnet stryker`), reached
      through npx / pnpm exec / uvx / env assignments / time / cd x && ...
  G4  for the `software-engineer` agent: a full suite (a runner with no test path, or a path listed in `heavy_tests`),
      even through orion-run: the orchestrator runs those.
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
parentheses, backticks, comments, heredocs). A launch nested in `bash -c "..."`, `pwsh -Command "..."`, `eval`, a
variable program or an alias is NOT seen. The aim is to stop an agent's mistake, not a person working around it.

Fail open: malformed input, an unreadable config or any internal error exits 0 with no output, like the other gates.
Python 3.9+, standard library only.
"""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the launcher runs with -I: sibling modules are not on the path
import split_task_gate  # noqa: E402  (config location, heavy_tests and the full-suite test are shared with it)

GATED_TOOLS = {'Bash', 'PowerShell'}
WORKER = 'software-engineer'
ORION_RUN = 'orion-run'
RUN_OPTIONS_WITH_VALUE = {'--label', '--wait-max'}
SAFE_FLAGS = {'--collect-only', '--co', '--version', '--help', '-h', '--list-tests', '--fixtures', '--markers'}
ENV_ASSIGN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
PYTHON = re.compile(r'^(?:python|pythonw|py|pypy)\d*(?:\.\d+)*$')
DURATION = re.compile(r'^\d+(?:\.\d+)?[smhd]?$')
FLOW = {'then', 'do', 'else', 'elif', 'if', 'while', 'until', '!', '{', 'time', 'nohup', 'exec', 'command', 'call',
        'builtin', '&'}
RUNNERS = {'pytest', 'py.test', 'vitest', 'jest', 'karma', 'stryker', 'dotnet-stryker'}
RUN_SUBCOMMANDS = {'vitest': {'run', 'watch'}, 'karma': {'start'}, 'stryker': {'run'}, 'dotnet-stryker': {'run'}}
MODULE_RUNNERS = {'pytest'}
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
                    'mkdir', 'touch', 'tee', 'sort', 'uniq', 'cut', 'tr', 'diff', 'gh', 'code', 'vim', 'nano', 'notepad'}
PROGRAM_EXTENSIONS = ('.exe', '.cmd', '.bat', '.ps1', '.sh')
SEGMENT_TEXT_MAX = 300


class Token:
    __slots__ = ('text', 'start', 'end', 'quoted')

    def __init__(self, text, start, end, quoted):
        self.text, self.start, self.end, self.quoted = text, start, end, quoted


def split_segments(cmd: str) -> list:
    """Split a shell command into segments (lists of Token). Quotes make one token and hide separators; backslash is literal
    (Windows paths) except before a newline or an escaped quote inside double quotes."""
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
                if c == '"' and cmd[j] == '\\' and j + 1 < n and cmd[j + 1] in '"\\':
                    j += 1
                buf.append(cmd[j])
                j += 1
            i = j + 1
            continue
        if c == '\\' and i + 1 < n and cmd[i + 1] in '\r\n':  # line continuation
            i += 2 if cmd[i + 1] == '\n' or cmd[i + 2:i + 3] != '\n' else 3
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
            m = re.compile(r'<<-?[ \t]*([\'"]?)([^\s\'"<>|&;()]+)\1').match(cmd, i)
            if m:
                end_token(i)
                heredocs.append(m.group(2))
                i = m.end()
                continue
        if c == '\n':
            end_token(i)
            end_segment()
            i += 1
            while heredocs:  # skip the body of each pending heredoc
                delimiter = heredocs.pop(0)
                while i < n:
                    eol = cmd.find('\n', i)
                    eol = n if eol < 0 else eol
                    line = cmd[i:eol].strip()
                    i = min(eol + 1, n)
                    if line == delimiter:
                        break
            continue
        if c in ';|`()':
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


def skip_options(words: list, i: int, valued=frozenset()) -> int:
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
        elif lw in FLOW:
            i += 1
        elif lw in ('env', 'sudo'):
            i = skip_options(words, i + 1, {'-u', '-C', '-g', '-h'})
        elif lw == 'timeout':
            i = skip_options(words, i + 1, {'-s', '-k', '--signal', '--kill-after'})
            i += 1 if i < len(words) and DURATION.match(words[i]) else 0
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

    def __init__(self, name, args, through=False, inner_words=None):
        self.name, self.args, self.through, self.inner_words = name, args, through, inner_words or []


def resolve(words: list):
    """Launch for `words` starting at the program word, or None when it is not a test runner."""
    if not words:
        return None
    prog, rest = base_name(words[0]), words[1:]
    if prog == ORION_RUN:
        i = 0
        while i < len(rest) and rest[i] != '--':
            if rest[i] in RUN_OPTIONS_WITH_VALUE:
                i += 2
            elif rest[i].startswith('--label=') or rest[i].startswith('--wait-max='):
                i += 1
            else:
                break
        inner = rest[i + 1:] if i < len(rest) and rest[i] == '--' else rest[i:]
        return Launch(ORION_RUN, [], through=True, inner_words=inner[command_position(inner):])
    if prog in RUNNERS:
        return runner(prog, rest)
    if PYTHON.match(prog):
        k = 0
        while k < len(rest):
            w = rest[k]
            if w == '-m' and k + 1 < len(rest):
                return runner(rest[k + 1], rest[k + 2:]) if rest[k + 1] in MODULE_RUNNERS else None
            if w.startswith('-m') and len(w) > 2 and not w.startswith('--'):
                return runner(w[2:], rest[k + 1:]) if w[2:] in MODULE_RUNNERS else None
            if w in ('-c', '-') or not w.startswith('-'):
                return None
            k += 2 if w in ('-X', '-W') else 1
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
        return resolve(rest[i:]) if i < len(rest) else None
    if prog in PACKAGE_MANAGERS:
        return package_manager(prog, rest)
    if prog in RUN_WRAPPERS:
        i = skip_options(rest, 0, VALUED_WRAPPER_OPTIONS)
        if rest[i:i + 1] == ['tool'] and rest[i + 1:i + 2] == ['run']:  # uv tool run
            i += 1
        if rest[i:i + 1] == ['run']:
            i = skip_options(rest, i + 1, VALUED_WRAPPER_OPTIONS)
            return resolve(rest[i:]) if i < len(rest) else None
    return None


def runner(name: str, args: list, subcommands=None):
    """A Launch unless the arguments only ask for information (--collect-only, --version, --help ...)."""
    if any(a in SAFE_FLAGS for a in args):
        return None
    subs = subcommands if subcommands is not None else RUN_SUBCOMMANDS.get(name, ())
    if args and args[0] in subs:
        args = args[1:]
    return Launch(name, args)


def package_manager(prog: str, rest: list):
    i = skip_options(rest, 0, VALUED_WRAPPER_OPTIONS)
    if i >= len(rest):
        return None
    word, tail = rest[i], rest[i + 1:]
    if word in ('exec', 'dlx', 'x') and prog != 'bun':
        j = skip_options(tail, 0, VALUED_WRAPPER_OPTIONS)
        return resolve(tail[j:]) if j < len(tail) else None
    if word in ('test', 't', 'tst') or (prog in ('pnpm', 'yarn') and word.startswith('test')):
        return runner(prog + ' ' + word, tail)
    if word in ('run', 'run-script') and tail:
        j = skip_options(tail, 0, VALUED_WRAPPER_OPTIONS)
        if j < len(tail) and tail[j].startswith('test'):
            return runner('%s run %s' % (prog, tail[j]), tail[j + 1:])
    return None


def compile_patterns(config: dict):
    """(compiled heavy_commands, notes for the entries that are not valid regexes)."""
    value = config.get('heavy_commands')
    patterns, notes = [], []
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


def is_full_suite(launch: Launch, fragments: list) -> bool:
    """A run with no test path, an argument that is `.` or a top-level tests folder, or a path listed in heavy_tests."""
    for arg in launch.args:
        normal = arg.replace('\\', '/').lower()
        if any(f.replace('\\', '/').lower() in normal for f in fragments):
            return True
    return split_task_gate.suite_command_hit(re.match(r'(?P<args>.*)', ' '.join(launch.args), re.S))


def evaluate(words: list, patterns: list):
    """(launch or None, heavy command matched). `words` start at the program word."""
    launch = resolve(words)
    if launch is not None:
        return launch, False
    if words and base_name(words[0]) not in MENTION_PROGRAMS:
        text = ' '.join(words)
        return None, any(p.search(text) for p in patterns)
    return None, False


def inspect(command: str, patterns: list, fragments: list, worker: bool):
    """(kind, replacement text) for the first offending segment, else (None, None). Kind 'lock': a launch outside
    orion-run. Kind 'worker': a software-engineer asked for a full suite or a heavy command (even through orion-run)."""
    for tokens in split_segments(command):
        tokens = drop_redirections(tokens)
        words = [t.text for t in tokens]
        i = command_position(words)
        if i >= len(words):
            continue
        launch, heavy = evaluate(words[i:], patterns)
        text = ' '.join(command[tokens[i].start:tokens[-1].end].split())[:SEGMENT_TEXT_MAX]
        if launch is not None and launch.through:  # compliant, except a worker's full suite
            launch, heavy = evaluate(launch.inner_words, patterns) if launch.inner_words else (None, False)
            if worker and (heavy or (launch is not None and is_full_suite(launch, fragments))):
                return 'worker', text
            continue
        if launch is None and not heavy:
            continue
        if worker and (heavy or is_full_suite(launch, fragments)):
            return 'worker', text
        return 'lock', text
    return None, None


REASON_LOCK = ('heavy_run_gate: this starts a heavy run outside the machine lock. Run instead: orion-run -- %s . It waits '
               'its turn (one heavy run at a time) and runs at low priority.')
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
        kind, text = inspect(command, patterns, fragments, worker)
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
