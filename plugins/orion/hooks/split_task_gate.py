"""PreToolUse gate: a worker assignment must say how the work was split.

Why (decision 2026-11-20): the written rule "split big stages into ~15-minute tasks, each a fresh agent"
(skill `orchestrate-stages`, Task size) was skipped when briefing one round-2 worker; that one big task
grew to a 216k-token context and cost about US$5.7. A written rule is context, not a lock, so this hook makes the
decision explicit before the launch.

What it checks: an Agent call with `subagent_type` `software-engineer` must contain, at the start of a line, either
  `Task: N of M`  (1 <= N <= M), or
  `Task: single, estimate: <F> files, <M> min, reason: <at least 10 characters>`
(the older `Task: single, reason: ...` is still accepted).
Anything else for that agent is blocked (exit 2) with the fix on stderr. Other agents and tools pass (exit 0).

Size warning (decision 2026-11-24, warn but do not block): a single task with no parseable estimate, or with more than
the budget (default 15 min and 5 files; `task_budget_min` and `task_budget_files` in .claude/orion.json, a bad value
falls back to the default) is still allowed, and the hook prints on stdout, with exit 0:
  {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "<warning>"}}
Per the official hooks documentation, Claude Code wraps `additionalContext` in a system reminder next to the tool result
and the model reads it. `permissionDecision` is deliberately not set, so the user's permission prompts still apply.
`Task: N of M` passes silently.
It cannot judge whether the split is good; it only makes sure the decision was taken. The rounds log shows the cost.

Brief gate (decision 2026-11-27, blocks): for `software-engineer` and `architecture-reviewer` launches the hook also
checks the brief and denies it (exit 2, the fix on stderr) when
  1. it has no `Risk: <High|Medium|Low> (trigger: <why>)` line, or no `Tests: <scope>` line (one line each, at the start
     of a line, keys case-insensitive; the trigger text only needs to be present after the word `trigger:`);
  2. its `Tests:` line(s) (the line and the indented lines that continue it; nothing else of the brief is read) ask for the
     full suite or the whole tests folder, name a test listed in `heavy_tests` of .claude/orion.json, or ask for hand-made
     mutants instead of orion-mutate. A bare test command is a full run only when it has no filter option and no argument
     other than `.` or a top-level tests folder (`pytest tests/hooks` is a target). A phrase that forbids the thing
     ("no full suite", "skip test_x", "test_x stays with the orchestrator") does not count.
  The Risk and Tests keys accept an optional list bullet and `**` around them. This is a lint, not a parser: other
  runners and synonyms get through.
The one honest escape: a line `Tests-override: <reason of at least 10 characters>` lets a brief name a heavy run on
purpose (rule 2 only, never the missing lines; the Risk and Tests lines are still required). The launch is allowed, logged with rule `override`, and
a one-line reminder goes to additionalContext. Other agent types are never touched.
Every deny and every override appends one JSON line {date, agent, rule, phrase, action} to
`.claude/orion-brief-lint.jsonl` (phrase: at most 80 characters of the matched text, empty for a missing line; no other
brief text). The brief gate fails open: an error in it never blocks a launch and never changes the Task-line gate.

Unreadable input passes (exit 0): this is a process gate, not a data protection, and it must never break a session.
"""
import datetime
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the launcher runs with -I: sibling modules are not on the path

import safe_path  # noqa: E402

GATED_AGENTS = {'software-engineer'}
LINTED_AGENTS = {'software-engineer', 'architecture-reviewer'}
SPLIT = re.compile(r'^\s*Task:\s*(\d{1,6})\s+of\s+(\d{1,6})\b', re.M)
SINGLE = re.compile(r'^\s*Task:\s*single\s*,(?P<rest>[^\n]*)', re.M)
REASON = re.compile(r'\breason:\s*\S.{9,}')
UNIT = r'(?:files?|min(?:ute)?s?)\b'
NOTE = r'(?:\s*\([^(),\r\n]{0,60}\))?'  # a short parenthetical after a value; a comma or ")" inside never matches
ESTIMATE = re.compile(r'(?:^|,)\s*estimate:\s*(\d{1,6})\s*(' + UNIT + r')' + NOTE + r'\s*,\s*(\d{1,6})\s*(' + UNIT + r')' + NOTE, re.I)
SETTINGS = Path('.claude') / 'orion.json'
DEFAULT_BUDGET_MIN = 15
DEFAULT_BUDGET_FILES = 5
FIX = ('split_task_gate: the assignment for {agent} does not say how the work was split. Add a line at the start '
       'of a line: "Task: N of M" (one task per family of findings or independent piece, each to a fresh agent), '
       'or "Task: single, estimate: <F> files, <M> min, reason: <why one task is enough>". See skill orchestrate-stages, "Task size".')


def split_ok(prompt: str) -> bool:
    return any(1 <= int(n) <= int(m) for n, m in SPLIT.findall(prompt))


def single_line(prompt: str):
    """The text after `Task: single,` of the first single line that carries a reason, else None."""
    for m in SINGLE.finditer(prompt):
        if REASON.search(m.group('rest')):
            return m.group('rest')
    return None


def budget(project_dir: Path, key: str, default: int) -> int:
    try:
        value = json.loads((project_dir / SETTINGS).read_text(encoding='utf-8')).get(key)
    except (OSError, ValueError, AttributeError):
        return default
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def estimate(rest: str):
    """(files, minutes) from `estimate: <F> files, <M> min` in either order and with min/mins/minutes, else None."""
    m = ESTIMATE.search(rest)
    if not m:
        return None
    by_unit = {('files' if m.group(k + 1).lower().startswith('f') else 'min'): int(m.group(k)) for k in (1, 3)}
    return (by_unit['files'], by_unit['min']) if len(by_unit) == 2 else None


def size_warning(rest: str, max_min: int, max_files: int):
    """A warning text when the single task has no estimate or is above the budget, else None."""
    fix = ('Split it into "Task: N of M" with a fresh agent per piece, or correct the estimate from the touch points '
           '(files to edit and tests to run).')
    m = estimate(rest)
    if not m:
        return ('split_task_gate: this software-engineer assignment is "Task: single" without an estimate. The expected '
                'form is "Task: single, estimate: <F> files, <M> min, reason: <why>" (budget: %d files, %d min). %s'
                % (max_files, max_min, fix))
    files, minutes = m
    over = []
    if files > max_files:
        over.append('%d files (budget %d)' % (files, max_files))
    if minutes > max_min:
        over.append('%d min (budget %d)' % (minutes, max_min))
    if not over:
        return None
    return 'split_task_gate: this "Task: single" estimates %s. %s' % (' and '.join(over), fix)


# --- Brief gate -------------------------------------------------------------------------------------------
# A lint, not a parser: it reads the `Tests:` line(s) of the brief and nothing else (decision 2026-11-27, review round 0:
# scanning the whole brief denied legitimate briefs that only quote or mention a heavy run).
KEY_OPEN = r'^[ \t]*(?:[-*][ \t]+)?(?:\*\*|__)?'          # optional list bullet and bold marker before a key
KEY_CLOSE = r'[ \t]*(?:\*\*|__)?[ \t]*:[ \t]*(?:\*\*|__)?[ \t]*'  # optional bold marker around the colon
RISK_LINE = re.compile(KEY_OPEN + r'Risk' + KEY_CLOSE + r'(?:high|medium|low)(?=[ \t(,]|$)[^\n]*\btrigger:[ \t]*[^\s)]',
                       re.I | re.M)
TESTS_LINE = re.compile(KEY_OPEN + r'Tests' + KEY_CLOSE + r'(?P<body>\S[^\n]*)', re.I | re.M)
OVERRIDE_LINE = re.compile(r'^\s*Tests-override:[ \t]*(?P<reason>[^\n]*)', re.I | re.M)
OVERRIDE_MIN = 10
RULE_QUOTE = ('Rule (skill orion:risk-levels, "Which tests to run"): workers run only their new tests and the touched '
              'area; the orchestrator runs the full suite once per batch and every heavy run; reviewers run fast tests, '
              'their attacks and the slow tests their findings touch.')
MISSING = {
    'missing_risk': 'the brief has no line "Risk: <High|Medium|Low> (trigger: <why>)" at the start of a line.',
    'missing_tests': 'the brief has no line "Tests: <scope>" at the start of a line (which tests this agent runs and which '
                     'the orchestrator runs).',
}
ESCAPE = ('If the Tests line really needs it, add a line "Tests-override: <reason, at least %d characters>"; the launch is '
          'then allowed and logged.' % OVERRIDE_MIN)
LINT_LOG = Path('.claude') / 'orion-brief-lint.jsonl'
PHRASE_MAX = 80
NEGATION = re.compile(r"\b(?:never|not|no|don'?t|without|avoid|nor|neither|skip|skipping|leave|leaving|exclude|excluding|"
                      r"instead\s+of|rather\s+than|orchestrator\s+(?:runs|keeps|owns|handles))\b", re.I)
NEGATION_AFTER = re.compile(r"\b(?:stays?|belongs?|remains?|reserved\s+for|left\s+for|is\s+for)\b[^.;\n]{0,25}"
                            r"\borchestrator\b|\borchestrator\s+(?:runs|keeps|owns|handles)\b", re.I)
NEGATION_WORDS = 6
BOUNDARY = re.compile(r'[.!?;:\n]')
SUITE_WORDS = re.compile(r'\b(?:full|whole|entire|complete)\s+(?:test[ -])?suite\b|\bsuite\s+in\s+full\b|'
                         r'\b(?:whole|entire|complete)\s+tests?\s+(?:folder|dir(?:ectory)?)\b|'
                         r'\b(?:all|every)\s+(?:of\s+)?(?:the\s+)?tests?\s+(?:in|of|across)\s+the\s+'
                         r'(?:repo\w*|project|solution|codebase|suite)\b', re.I)
SUITE_COMMAND = re.compile(r'\b(?P<cmd>pytest|dotnet\s+test|vitest(?:\s+run)?|jest|tox|npm\s+(?:run\s+)?t(?:est)?|'
                           r'make\s+test|cargo\s+test|mvn\s+test|go\s+test)\b'
                           r'(?P<args>[^;&|`()\n,]*?)(?=\s(?:and|then|before|after|once|when|at)\s|[;&|`()\n,]|(?<![./\s])\.(?:\s|$)|$)',
                           re.I)
FILTER_OPTION = re.compile(r'(?:^|\s)(?:-k|-m|-t|--filter|--lf|--last-failed|--testNamePattern|--grep|--changed)\b', re.I)
VALUED_OPTION = re.compile(r'(?:^|\s)(?:-n|-p|-c|-W|-o|--maxfail|--rootdir|--durations|--tb|--timeout|--junitxml|'
                           r'--junit-xml|--import-mode|--basetemp|--log-level|--configuration|--framework|--logger|'
                           r'--settings|--results-directory|--reporter|--config|-f|-r|--cov|--cov-report|--ignore|'
                           r'--ignore-glob|--deselect)\s+\S+', re.I)  # --ignore/--deselect narrow a run, still a full suite
FULL_TARGETS = {'.', './', 'tests', 'test', 'tests/', 'test/', './tests', './test', './tests/', './test/', '...', './...'}
MUTANT = r'mutants?|mutations?'
BY_HAND = r'by\s+hand|manual\w*|hand[- ]?(?:made|mak\w*|writ\w*|craft\w*|roll\w*)'
MANUAL_MUTANTS = re.compile(r'\b(?:%s)\b[^.\n]{0,30}?\b(?:%s)\b|\b(?:%s)\b[^.\n]{0,30}?\b(?:%s)\b'
                            % (BY_HAND, MUTANT, MUTANT, BY_HAND), re.I)
RULES = {
    'full_suite': 'Workers and reviewers run only their new tests and the touched area, with -x; the orchestrator runs the '
                  'full suite once per batch (skill risk-levels, "Which tests to run").',
    'heavy_test': 'This test is listed in heavy_tests of .claude/orion.json: only the orchestrator starts heavy runs, one at '
                  'a time (skill risk-levels, "Which tests to run").',
    'manual_mutants': 'Mutants come from orion-mutate --base <ref> only, never hand-made ones (skill risk-levels, '
                      '"Mutants run once").',
}


def tests_text(prompt: str) -> str:
    """The `Tests:` line(s) of the brief: the text after the key, plus the indented lines that continue it."""
    lines = prompt.split('\n')
    out = []
    for i, line in enumerate(lines):
        m = TESTS_LINE.match(line)
        if not m:
            continue
        out.append(m.group('body'))
        for follow in lines[i + 1:]:
            if not follow.strip() or not follow[0] in ' \t':
                break
            out.append(follow.strip())
    return '\n'.join(out)


def negated(text: str, start: int, end: int) -> bool:
    """True when a negation or the orchestrator keeping the run is within a few words before `start` or right after
    `end`, in the same sentence."""
    before = text[:start]
    cut = max((m.end() for m in BOUNDARY.finditer(before)), default=0)
    if NEGATION.search(' '.join(before[cut:].split()[-NEGATION_WORDS:])):
        return True
    after = text[end:]
    stop = BOUNDARY.search(after)
    return bool(NEGATION_AFTER.search(' '.join((after[:stop.start()] if stop else after).split()[:NEGATION_WORDS + 2])))


def suite_command_hit(m) -> bool:
    """A test command that runs a whole suite: no filter option and no positional argument other than `.` or a top-level
    tests folder (any other folder, file or module is a target, `pytest tests/hooks` included)."""
    args = m.group('args')
    if FILTER_OPTION.search(args):
        return False
    tokens = [t.strip('\'"`').replace('\\', '/') for t in VALUED_OPTION.sub(' ', args).split()]  # Windows paths
    positional = [t for t in tokens if t != '--' and not t.startswith('-')]
    return all(t.lower() in FULL_TARGETS or t.lower().endswith('.sln') for t in positional)


def command_phrase(m) -> str:
    """The keyword plus the first argument only, with any `=value` removed (the log keeps no more than that)."""
    first = (m.group('args').split() or [''])[0].split('=')[0]
    return ' '.join(m.group('cmd').split() + ([first] if first else []))


def first_hit(text: str, regex, accept=lambda m: True, phrase=lambda m: m.group(0).strip()):
    """The phrase of the first match of `regex` that `accept`s and is not negated, else None."""
    for m in regex.finditer(text):
        if accept(m) and not negated(text, m.start(), m.end()):
            return phrase(m)
    return None


def heavy_tests(project_dir: Path) -> list:
    try:
        value = json.loads((project_dir / SETTINGS).read_text(encoding='utf-8')).get('heavy_tests')
    except (OSError, ValueError, AttributeError):
        return []
    return [v.strip() for v in value if isinstance(v, str) and v.strip()] if isinstance(value, list) else []


def lint_brief(prompt: str, project_dir: Path) -> list:
    """[(rule, phrase)] for each rule the Tests line(s) break; the phrase is cut to PHRASE_MAX characters."""
    text = tests_text(prompt)
    hits = []
    phrase = first_hit(text, SUITE_WORDS) or first_hit(text, SUITE_COMMAND, suite_command_hit, command_phrase)
    if phrase:
        hits.append(('full_suite', phrase))
    for fragment in heavy_tests(project_dir):
        phrase = first_hit(text, re.compile(re.escape(fragment), re.I))
        if phrase:
            hits.append(('heavy_test', phrase))
            break
    phrase = first_hit(text, MANUAL_MUTANTS)
    if phrase:
        hits.append(('manual_mutants', phrase))
    return [(rule, ' '.join(text.split())[:PHRASE_MAX]) for rule, text in hits]


def log_lint(project_dir: Path, agent: str, records: list) -> None:
    """Append one JSON line per record (rule, phrase, action): date, agent, rule, phrase, action. Nothing else."""
    if not records:
        return
    try:
        path = project_dir / LINT_LOG
        if not safe_path.plain_target(path, project_dir):  # a link or hard link could redirect the write: skip it
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        if not safe_path.plain_target(path, project_dir):  # the folder did not exist before the first check
            return
        today = datetime.date.today().isoformat()
        with open(path, 'a', encoding='utf-8') as f:
            for rule, phrase, action in records:
                f.write(json.dumps({'date': today, 'agent': agent, 'rule': rule, 'phrase': phrase, 'action': action}) + '\n')
    except Exception:  # measurement must never break a launch
        pass


def has_override(prompt: str) -> bool:
    return any(len(m.group('reason').strip()) >= OVERRIDE_MIN for m in OVERRIDE_LINE.finditer(prompt))


def brief_gate(prompt: str, project_dir: Path, agent: str):
    """(stderr message or None, additionalContext reminder or None); logs every deny and override. Fails open."""
    try:
        missing = [rule for rule, regex in (('missing_risk', RISK_LINE), ('missing_tests', TESTS_LINE))
                   if not regex.search(prompt)]
        hits = lint_brief(prompt, project_dir)
        override = bool(hits) and has_override(prompt)
        records = [(rule, '', 'deny') for rule in missing]
        if override:
            records += [] if missing else [('override', ('%s: %s' % hit)[:PHRASE_MAX], 'override') for hit in hits]
        else:
            records += [(rule, phrase, 'deny') for rule, phrase in hits]
        log_lint(project_dir, agent, records)
        problems = [MISSING[rule] for rule in missing]
        if not override:
            problems += ['the Tests line says "%s". %s' % (phrase, RULES[rule]) for rule, phrase in hits]
        if problems:
            tail = '' if override or not hits else ' ' + ESCAPE
            return ('brief_gate: launch of %s denied. %s %s%s' % (agent, ' '.join(problems), RULE_QUOTE, tail), None)
        if override:
            return None, ('brief_gate: Tests-override accepted for %s; heavy runs belong to the orchestrator, one at a '
                          'time (skill orion:risk-levels, "Which tests to run").' % agent)
    except Exception:
        pass
    return None, None


def main() -> int:
    sys.stderr.reconfigure(encoding='utf-8')
    try:
        payload = json.loads(sys.stdin.read() or '{}')
    except ValueError:
        return 0
    if not isinstance(payload, dict) or not isinstance(payload.get('tool_input') or {}, dict):
        return 0
    tool_input = payload.get('tool_input') or {}
    agent = tool_input.get('subagent_type')
    # Plugin agents are namespaced (orion:software-engineer); match the bare name too.
    bare = str(agent or '').split(':')[-1]
    if payload.get('tool_name') not in ('Agent', 'Task') or bare not in GATED_AGENTS | LINTED_AGENTS:
        return 0
    project_dir = Path(os.environ.get('CLAUDE_PROJECT_DIR') or payload.get('cwd') or '.')
    warnings = []
    if bare in GATED_AGENTS:
        try:
            rc, warning = gate(agent, tool_input, project_dir)
        except Exception:  # fail closed for the gated agent: an unexpected error must not let a launch through
            print(FIX.format(agent=agent), file=sys.stderr)
            return 2
        if rc:
            return rc
        warnings.extend([warning] if warning else [])
    denial, reminder = brief_gate(str(tool_input.get('prompt') or ''), project_dir, bare)
    if denial:
        print(denial, file=sys.stderr)
        return 2
    warnings.extend([reminder] if reminder else [])
    if warnings:
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': '\n'.join(warnings)}}))
    return 0


def gate(agent, tool_input, project_dir):
    """(exit code, size warning or None) for the Task line of a gated agent."""
    prompt = str(tool_input.get('prompt') or '')
    if split_ok(prompt):
        return 0, None
    rest = single_line(prompt)
    if rest is not None:
        return 0, size_warning(rest, budget(project_dir, 'task_budget_min', DEFAULT_BUDGET_MIN),
                               budget(project_dir, 'task_budget_files', DEFAULT_BUDGET_FILES))
    print(FIX.format(agent=agent), file=sys.stderr)
    return 2, None


if __name__ == '__main__':
    sys.exit(main())
