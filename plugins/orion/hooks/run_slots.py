"""Resource slots for orion-run: settings and the weight of a run (pure functions, no locking).

Machine-wide settings live in the user file `~/.claude/orion.json`; the project file `.claude/orion.json` may only make
them stricter (`"heavy_run_mode": "serial"` wins over a user `slots`; a project `slots` or budget key is ignored).

Keys: heavy_run_mode (serial | slots, default serial), cpu_slots (default floor(0.75 x logical CPUs), 1 .. CPUs),
ram_margin_gb (default 2, >= 0). An invalid value falls back to its default and adds one note; nothing here raises on bad
input. The budget is derived from the CPU count of the current machine at every run and is never written to a file (a user
file can be synced between machines); a cpu_slots written by hand is clamped to 1 .. CPUs of this machine, with a note.

Weight of a run (`infer_weight`): the argv is parsed with the functions of heavy_run_gate (no second tokenizer). A full
suite, `-m slow`, a heavy_commands match, an unknown command or a request above the budget is exclusive.

Python 3.9+, standard library only.
"""
import json
import math
import os
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the launcher runs with -I: sibling modules are not on the path
import heavy_run_gate  # noqa: E402
import split_task_gate  # noqa: E402

USER_FILE = Path('.claude') / 'orion.json'
MODE_SERIAL = 'serial'
MODE_SLOTS = 'slots'
MODES = (MODE_SERIAL, MODE_SLOTS)
CPU_FRACTION = 0.75
DEFAULT_RAM_MARGIN_GB = 2.0
RAM_PER_CPU_GB = 0.5
HALF_RUNNERS = {'vitest', 'jest', 'karma', 'playwright test', 'ng test', 'dotnet test'}
PACKAGE_TEST = re.compile(r'^(?:npm|pnpm|yarn|bun) (?:test|t|tst|test:\S*|run test(?::\S*)?|run-script test(?::\S*)?)$')
SLOW_WORD = re.compile(r'\bslow\b', re.I)
NOT_BEFORE = re.compile(r'(?:^|\W)not\s+\(*\s*$', re.I)
XDIST_AUTO = ('auto', 'logical')


@dataclass(frozen=True)
class Settings:
    heavy_run_mode: str
    cpu_slots: int
    ram_margin_gb: float
    notes: tuple = ()


@dataclass(frozen=True)
class Weight:
    cpu: int
    ram_gb: float
    exclusive: bool
    xdist_auto: bool
    reason: str


# ---------------------------------------------------------------------------------------------------- settings

def cpu_count() -> int:
    """Logical CPUs of this machine; 1 when the system does not say."""
    return os.cpu_count() or 1


def default_cpu_slots() -> int:
    count = cpu_count()
    return max(1, min(count, math.floor(CPU_FRACTION * count)))


def user_file(home=None) -> Path:
    return (Path(home) if home is not None else Path.home()) / USER_FILE


def read_json_file(path: Path):
    """(dict, note). A missing file is ({}, None); an unreadable or malformed one is ({}, note)."""
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as exc:
        return {}, 'orion-run: %s could not be read (%s); defaults are used. Fix or delete the file.' % (path, str(exc)[:80])
    try:
        data = json.loads(text)
    except ValueError:
        return {}, 'orion-run: %s is not valid JSON; defaults are used. Fix the file.' % path
    if not isinstance(data, dict):
        return {}, 'orion-run: %s must hold a JSON object; defaults are used. Fix the file.' % path
    return data, None


def is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def check_mode(value, where, notes):
    if value in MODES:
        return value
    notes.append('orion-run: heavy_run_mode in %s must be "serial" or "slots", not %r; "serial" is used.' % (where, value))
    return None


def check_cpu_slots(value, where, notes, maximum):
    if isinstance(value, int) and not isinstance(value, bool) and value > maximum:
        notes.append('orion-run: cpu_slots in %s is %d but this machine has %d logical CPUs; %d is used.'
                     % (where, value, maximum, maximum))
        return maximum
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    notes.append('orion-run: cpu_slots in %s must be a whole number from 1 to %d, not %r; the default is used.'
                 % (where, maximum, value))
    return None


def check_margin(value, where, notes):
    if is_number(value) and value >= 0:
        return float(value)
    notes.append('orion-run: ram_margin_gb in %s must be a number >= 0, not %r; the default (%g) is used.'
                 % (where, value, DEFAULT_RAM_MARGIN_GB))
    return None


def load_settings(project_dir, home=None) -> Settings:
    """Merge the user and project files. The project can only tighten: a project "serial" wins; the rest of it is ignored."""
    notes = []
    user_path = user_file(home)
    user, note = read_json_file(user_path)
    notes.extend([note] if note else [])
    project_path = Path(project_dir) / split_task_gate.SETTINGS
    project, note = read_json_file(project_path)
    notes.extend([note] if note else [])
    maximum = cpu_count()
    if not os.cpu_count():
        notes.append('orion-run: the number of CPUs of this machine is unknown; 1 is assumed.')
    mode = check_mode(user['heavy_run_mode'], user_path, notes) if 'heavy_run_mode' in user else None
    slots = check_cpu_slots(user['cpu_slots'], user_path, notes, maximum) if 'cpu_slots' in user else None
    margin = check_margin(user['ram_margin_gb'], user_path, notes) if 'ram_margin_gb' in user else None
    if 'heavy_run_mode' in project:
        project_mode = check_mode(project['heavy_run_mode'], project_path, notes)
        mode = MODE_SERIAL if project_mode == MODE_SERIAL else mode
    return Settings(mode or MODE_SERIAL, slots or default_cpu_slots(),
                    DEFAULT_RAM_MARGIN_GB if margin is None else margin, tuple(notes))


# ------------------------------------------------------------------------------------------------------ weight

def half_budget(settings: Settings) -> int:
    return max(1, settings.cpu_slots // 2)


def exclusive_weight(settings: Settings, reason: str) -> Weight:
    return Weight(settings.cpu_slots, RAM_PER_CPU_GB * settings.cpu_slots, True, False, reason)


def sized(settings: Settings, cpu: int, reason: str, xdist_auto: bool = False) -> Weight:
    """A shared weight of `cpu` slots, or exclusive when it is above the budget."""
    if cpu > settings.cpu_slots:
        return exclusive_weight(settings, '%s: %d slots is above the budget of %d' % (reason, cpu, settings.cpu_slots))
    return Weight(cpu, RAM_PER_CPU_GB * cpu, False, xdist_auto, reason)


def pytest_workers(args: list):
    """The -n value of a pytest command line (int, 'auto', 'logical') or None when there is none."""
    for k, arg in enumerate(args):
        value = None
        if arg in ('-n', '--numprocesses') and k + 1 < len(args):
            value = args[k + 1]
        elif arg.startswith('--numprocesses='):
            value = arg.split('=', 1)[1]
        elif arg.startswith('-n') and len(arg) > 2 and not arg.startswith('--'):
            value = arg[2:]
        if value is not None:
            if value in XDIST_AUTO:
                return value
            try:
                return int(value)
            except ValueError:
                return None
    return None


def has_slow_marker(args: list) -> bool:
    for k, arg in enumerate(args):
        value = None
        if arg == '-m' and k + 1 < len(args):
            value = args[k + 1]
        elif arg.startswith('-m') and len(arg) > 2 and not arg.startswith('--'):
            value = arg[2:].lstrip('=')
        if value is not None and selects_slow(value):
            return True
    return False


def selects_slow(expression: str) -> bool:
    """True when a -m expression has the word `slow` that is not directly negated (`not slow`)."""
    return any(not NOT_BEFORE.search(expression[:m.start()]) for m in SLOW_WORD.finditer(expression))


def config_list(project_config: dict, key: str) -> list:
    value = (project_config or {}).get(key)
    return [v.strip() for v in value if isinstance(v, str) and v.strip()] if isinstance(value, list) else []


def is_package_test(name: str) -> bool:
    return bool(PACKAGE_TEST.match(name))


def infer_weight(argv, settings: Settings, project_config, cwd=None) -> Weight:
    """The weight of the command `argv` (the words after `--`). Anything not recognised is exclusive."""
    words = list(argv)
    words = words[heavy_run_gate.command_position(words):]
    text = ' '.join(words)
    patterns, _notes = heavy_run_gate.compile_patterns(project_config or {})
    if any(p.search(text) for p in patterns):
        return exclusive_weight(settings, 'a heavy command of this project')
    launch = heavy_run_gate.resolve(words)
    if launch is None and any(w in heavy_run_gate.SAFE_FLAGS for w in words):
        info = [w for w in words if w not in heavy_run_gate.SAFE_FLAGS]
        if heavy_run_gate.resolve(info) is not None:  # --collect-only, --version, --help: no test runs
            return sized(settings, 1, 'a run that only lists tests or prints help')
    if launch is None:
        return exclusive_weight(settings, 'a command that is not a known test runner')
    cwd = Path(cwd) if cwd is not None else None
    if has_slow_marker(launch.args):
        return exclusive_weight(settings, 'the slow tests')
    if heavy_run_gate.is_full_suite(launch, config_list(project_config, 'heavy_tests'), cwd):
        return exclusive_weight(settings, 'the full test suite')
    if launch.name in ('pytest', 'py.test'):
        return pytest_weight(launch.args, settings)
    if launch.name in HALF_RUNNERS or is_package_test(launch.name):
        return sized(settings, half_budget(settings), 'a targeted %s run' % launch.name)
    return exclusive_weight(settings, 'a %s run' % launch.name)


def pytest_weight(args: list, settings: Settings) -> Weight:
    workers = pytest_workers(args)
    if workers in XDIST_AUTO:
        return sized(settings, half_budget(settings), 'pytest with %s workers' % workers, xdist_auto=True)
    if workers is None or workers <= 1:
        return sized(settings, 1, 'a targeted pytest run')
    return sized(settings, workers, 'pytest with %d workers' % workers)


def apply_overrides(weight: Weight, cpu=None, ram=None, exclusive: bool = False, settings: Settings = None) -> Weight:
    """Apply --cpu N (>= 1; above the budget means exclusive), --ram GB (>= 0) and --exclusive to an inferred weight."""
    if settings is None:
        raise ValueError('apply_overrides needs the settings (the budget) to clamp --cpu')
    if cpu is not None:
        if isinstance(cpu, bool) or not isinstance(cpu, int) or cpu < 1:
            raise ValueError('--cpu must be a whole number >= 1, not %r' % (cpu,))
        weight = replace(weight, cpu=cpu, ram_gb=RAM_PER_CPU_GB * cpu, exclusive=False, xdist_auto=False,
                         reason='--cpu %d' % cpu)
    if ram is not None:
        if not is_number(ram) or ram < 0:
            raise ValueError('--ram must be a number of GB >= 0, not %r' % (ram,))
        weight = replace(weight, ram_gb=float(ram))
    if exclusive or weight.cpu > settings.cpu_slots:
        weight = replace(weight, cpu=settings.cpu_slots, exclusive=True, xdist_auto=False,
                         ram_gb=float(ram) if ram is not None else RAM_PER_CPU_GB * settings.cpu_slots,
                         reason='--exclusive' if exclusive else '--cpu %d is above the budget of %d'
                         % (weight.cpu, settings.cpu_slots))
    return weight
