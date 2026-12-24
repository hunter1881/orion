"""Tests for hooks/run_slots.py: settings, budget persistence and weight inference (pure functions)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOOKS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HOOKS))
import run_slots  # noqa: E402
from run_slots import Settings, Weight  # noqa: E402

BUDGET = 12
SETTINGS = Settings('slots', BUDGET, 2.0)
HALF = BUDGET // 2


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding='utf-8')


class TempCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / 'home'
        self.project = Path(self._tmp.name) / 'project'
        self.home.mkdir()
        self.project.mkdir()
        self.user_file = self.home / '.claude' / 'orion.json'
        self.project_file = self.project / '.claude' / 'orion.json'

    def load(self):
        return run_slots.load_settings(self.project, home=self.home)


class LoadSettingsTest(TempCase):
    def test_defaults_without_any_file(self):
        s = self.load()
        self.assertEqual((s.heavy_run_mode, s.cpu_slots, s.ram_margin_gb, s.notes), ('serial', run_slots.default_cpu_slots(), 2.0, ()))

    def test_default_budget_is_three_quarters_of_cpus_at_least_one(self):
        for count, expected in ((16, 12), (8, 6), (4, 3), (2, 1), (1, 1)):
            with mock.patch('os.cpu_count', return_value=count):
                self.assertEqual(run_slots.default_cpu_slots(), expected, count)
        with mock.patch('os.cpu_count', return_value=None):
            self.assertEqual(run_slots.default_cpu_slots(), 1)

    def test_user_values_are_used(self):
        with mock.patch('os.cpu_count', return_value=16):
            write_json(self.user_file, {'heavy_run_mode': 'slots', 'cpu_slots': 10, 'ram_margin_gb': 3.5})
            s = self.load()
        self.assertEqual((s.heavy_run_mode, s.cpu_slots, s.ram_margin_gb, s.notes), ('slots', 10, 3.5, ()))

    def test_project_serial_wins_over_user_slots(self):
        write_json(self.user_file, {'heavy_run_mode': 'slots'})
        write_json(self.project_file, {'heavy_run_mode': 'serial'})
        self.assertEqual(self.load().heavy_run_mode, 'serial')

    def test_project_slots_is_ignored(self):
        write_json(self.project_file, {'heavy_run_mode': 'slots'})
        self.assertEqual(self.load().heavy_run_mode, 'serial')
        write_json(self.user_file, {'heavy_run_mode': 'serial'})
        self.assertEqual(self.load().heavy_run_mode, 'serial')

    def test_project_budget_keys_are_ignored(self):
        with mock.patch('os.cpu_count', return_value=16):
            write_json(self.user_file, {'heavy_run_mode': 'slots', 'cpu_slots': 8, 'ram_margin_gb': 4})
            write_json(self.project_file, {'cpu_slots': 16, 'ram_margin_gb': 0})
            s = self.load()
        self.assertEqual((s.heavy_run_mode, s.cpu_slots, s.ram_margin_gb), ('slots', 8, 4.0))

    def test_invalid_values_fall_back_with_one_note_each(self):
        cases = [
            ({'heavy_run_mode': 'turbo'}, 'heavy_run_mode'),
            ({'heavy_run_mode': 3}, 'heavy_run_mode'),
            ({'cpu_slots': 0}, 'cpu_slots'),
            ({'cpu_slots': -2}, 'cpu_slots'),
            ({'cpu_slots': 'many'}, 'cpu_slots'),
            ({'cpu_slots': 2.5}, 'cpu_slots'),
            ({'cpu_slots': True}, 'cpu_slots'),
            ({'ram_margin_gb': -1}, 'ram_margin_gb'),
            ({'ram_margin_gb': 'x'}, 'ram_margin_gb'),
            ({'ram_margin_gb': float('nan')}, 'ram_margin_gb'),
            ({'ram_margin_gb': False}, 'ram_margin_gb'),
        ]
        for data, key in cases:
            with self.subTest(data=data):
                write_json(self.user_file, json.dumps(data))
                s = self.load()
                self.assertEqual((s.heavy_run_mode, s.cpu_slots, s.ram_margin_gb),
                                 ('serial', run_slots.default_cpu_slots(), 2.0))
                self.assertEqual(len(s.notes), 1)
                self.assertIn(key, s.notes[0])

    def test_invalid_project_mode_adds_a_note_and_keeps_user_mode(self):
        write_json(self.user_file, {'heavy_run_mode': 'slots'})
        write_json(self.project_file, {'heavy_run_mode': 'bogus'})
        s = self.load()
        self.assertEqual(s.heavy_run_mode, 'slots')
        self.assertEqual(len(s.notes), 1)

    def test_malformed_or_wrong_type_json_gives_defaults_and_a_note(self):
        for text in ('{not json', '[1, 2]', '"text"', '', '\x00\xff'):
            with self.subTest(text=text):
                write_json(self.user_file, text)
                write_json(self.project_file, text)
                s = self.load()
                self.assertEqual((s.heavy_run_mode, s.cpu_slots, s.ram_margin_gb),
                                 ('serial', run_slots.default_cpu_slots(), 2.0))
                self.assertEqual(len(s.notes), 2)

    def test_unreadable_file_never_raises(self):
        self.user_file.mkdir(parents=True)  # a directory where the file should be
        s = self.load()
        self.assertEqual(s.heavy_run_mode, 'serial')
        self.assertEqual(len(s.notes), 1)

    def test_hand_written_cpu_slots_above_this_machine_is_clamped_with_a_note(self):
        write_json(self.user_file, {'heavy_run_mode': 'slots', 'cpu_slots': 12})
        with mock.patch('os.cpu_count', return_value=4):
            s = self.load()
        self.assertEqual(s.cpu_slots, 4)
        self.assertEqual(len(s.notes), 1)
        self.assertIn('cpu_slots', s.notes[0])

    def test_cpu_slots_equal_to_the_cpu_count_is_accepted_without_a_note(self):
        # Mutant `value > maximum` -> `>=`: exactly the machine's CPUs is valid, not a clamp.
        write_json(self.user_file, {'heavy_run_mode': 'slots', 'cpu_slots': 4})
        with mock.patch('os.cpu_count', return_value=4):
            s = self.load()
        self.assertEqual((s.cpu_slots, s.notes), (4, ()))

    def test_unknown_cpu_count_means_one_slot_with_a_note(self):
        with mock.patch('os.cpu_count', return_value=None):
            s = self.load()
            write_json(self.user_file, {'cpu_slots': 5})
            s2 = self.load()
        self.assertEqual((s.cpu_slots, len(s.notes)), (1, 1))
        self.assertEqual(s2.cpu_slots, 1)

    def test_budget_follows_the_current_machine_and_nothing_is_written(self):
        write_json(self.user_file, {'heavy_run_mode': 'slots'})
        before = self.user_file.read_bytes()
        for count, expected in ((1, 1), (2, 1), (4, 3), (8, 6), (16, 12), (64, 48)):
            with mock.patch('os.cpu_count', return_value=count):
                self.assertEqual(self.load().cpu_slots, expected, count)
        self.assertEqual(self.user_file.read_bytes(), before)
        self.assertFalse(hasattr(run_slots, 'ensure_user_budget'))

    def test_zero_ram_margin_is_valid(self):
        write_json(self.user_file, {'ram_margin_gb': 0})
        s = self.load()
        self.assertEqual((s.ram_margin_gb, s.notes), (0.0, ()))


class InferWeightTest(unittest.TestCase):
    def weight(self, command, config=None, cwd=None):
        return run_slots.infer_weight(command.split(), SETTINGS, config or {}, cwd)

    def check(self, command, cpu, exclusive=False, xdist_auto=False, config=None, cwd=None):
        w = self.weight(command, config, cwd)
        self.assertEqual((w.cpu, w.exclusive, w.xdist_auto), (cpu, exclusive, xdist_auto), '%s -> %r' % (command, w))
        want_ram = 0.5 * (BUDGET if exclusive else cpu)
        self.assertEqual(w.ram_gb, want_ram, command)
        self.assertTrue(w.reason and w.reason.isascii(), command)
        return w

    def test_pytest_with_explicit_workers(self):
        for command, cpu in (('pytest -n 4 tests/test_a.py', 4), ('pytest -n4 tests/test_a.py', 4),
                             ('pytest --numprocesses=3 tests/test_a.py', 3), ('pytest --numprocesses 5 tests/test_a.py', 5),
                             ('pytest tests/test_a.py -n 12', 12), ('pytest -n 0 tests/test_a.py', 1)):
            with self.subTest(command=command):
                self.check(command, cpu)

    def test_pytest_auto_uses_half_the_budget_and_flags_xdist(self):
        for command in ('pytest -n auto tests/test_a.py', 'pytest -n logical tests/test_a.py', 'pytest -nauto tests/test_a.py'):
            with self.subTest(command=command):
                self.check(command, HALF, xdist_auto=True)

    def test_pytest_without_workers_is_one_slot(self):
        self.check('pytest tests/test_a.py', 1)
        self.check('pytest tests/test_a.py::TestX::test_y -x', 1)
        self.check('pytest -k login tests/test_a.py', 1)

    def test_workers_above_the_budget_are_exclusive(self):
        self.check('pytest -n 13 tests/test_a.py', BUDGET, exclusive=True)
        self.check('pytest -n 12 tests/test_a.py', BUDGET)
        self.check('pytest -n 1000 tests/test_a.py', BUDGET, exclusive=True)

    def test_full_suite_is_exclusive(self):
        for command in ('pytest', 'pytest -n 4', 'pytest tests', 'pytest .', 'python -m pytest tests/', 'dotnet test App.sln',
                        'vitest', 'vitest run', 'jest', 'npm test', 'pnpm test', 'npm run test', 'karma start', 'ng test'):
            with self.subTest(command=command):
                self.check(command, BUDGET, exclusive=True)

    def test_heavy_tests_fragment_is_exclusive(self):
        config = {'heavy_tests': ['tests/e2e']}
        self.check('pytest tests/e2e/test_login.py', BUDGET, exclusive=True, config=config)
        self.check('pytest tests\\e2e\\test_login.py', BUDGET, exclusive=True, config=config)
        self.check('pytest tests/unit/test_login.py', 1, config=config)

    def test_slow_marker_is_exclusive(self):
        for command in ('pytest -m slow tests/test_a.py', 'pytest -m "slow or e2e" tests/test_a.py',
                        'pytest -m=slow tests/test_a.py', 'pytest -mslow tests/test_a.py'):
            with self.subTest(command=command):
                self.check(command, BUDGET, exclusive=True)
        for expr, exclusive in (('slow', True), ('slow or e2e', True), ('slow and not flaky', True), ('not flaky and slow', True),
                                ('not slow', False), ('unit and not slow', False), ('NOT  slow', False),
                                ('not (slow)', False), ('not slow or slow', True)):
            with self.subTest(expr=expr):
                w = run_slots.infer_weight(['pytest', '-m', expr, 'tests/test_a.py'], SETTINGS, {}, None)
                self.assertEqual((w.exclusive, w.cpu), (exclusive, BUDGET if exclusive else 1))
        self.check('pytest -m unit tests/test_a.py', 1)
        self.check('pytest -m slower tests/test_a.py', 1)

    def test_heavy_commands_match_is_exclusive(self):
        config = {'heavy_commands': [r'make\s+e2e', 'render']}
        self.check('make e2e', BUDGET, exclusive=True, config=config)
        self.check('python render.py --all', BUDGET, exclusive=True, config=config)
        self.check('pytest -n 2 tests/test_render.py', BUDGET, exclusive=True, config=config)

    def test_bad_heavy_commands_regex_is_skipped_not_raised(self):
        self.check('pytest tests/test_a.py', 1, config={'heavy_commands': ['(', 5, 'ok$x']})

    def test_targeted_runners_take_half_the_budget(self):
        for command in ('vitest run src/a.test.ts', 'npx vitest src/a.test.ts', 'jest src/a.test.ts',
                        'dotnet test tests/App.Tests.csproj', 'npx playwright test tests/login.spec.ts',
                        'playwright test tests/login.spec.ts', 'npm test -- src/a.test.ts', 'pnpm test -- src/a.test.ts', 'yarn test src/a.test.ts',
                        'npm run test -- src/a.test.ts', 'pnpm test:unit -- src/a.test.ts', 'ng test --include src/a.spec.ts'):
            with self.subTest(command=command):
                w = self.weight(command)
                if w.exclusive:
                    self.fail('%s should be half the budget: %r' % (command, w))
                self.assertEqual(w.cpu, HALF, command)
                self.assertEqual(w.ram_gb, 0.5 * HALF)

    def test_unknown_and_other_commands_are_exclusive(self):
        for command in ('make build', 'python script.py', 'dotnet stryker', 'stryker run', 'echo hi', 'ffmpeg -i a b', ''):
            with self.subTest(command=command):
                self.check(command, BUDGET, exclusive=True)

    def test_listing_and_help_runs_weigh_one_slot(self):
        for command in ('pytest --collect-only tests/test_a.py', 'pytest --co', 'pytest --collect-only', 'pytest --version',
                        'vitest --help', 'dotnet test --list-tests tests/A.csproj', 'python -m pytest --markers'):
            with self.subTest(command=command):
                self.check(command, 1)
        self.check('make --help', BUDGET, exclusive=True)

    def test_runner_path_forms_on_windows_and_posix(self):
        for command, cpu in (('python -m pytest tests/test_a.py', 1),
                             ('python3 -m pytest -n 3 tests/test_a.py', 3),
                             ('C:\\Python39\\python.exe -m pytest -n 2 tests\\test_a.py', 2),
                             ('/usr/bin/python3.11 -m pytest tests/test_a.py', 1),
                             ('.venv\\Scripts\\pytest.exe -n 2 tests\\test_a.py', 2),
                             ('./venv/bin/pytest -n 2 tests/test_a.py', 2),
                             ('uv run pytest tests/test_a.py', 1),
                             ('uv run pytest -n 4 tests/test_a.py', 4),
                             ('uv run python -m pytest -n 4 tests/test_a.py', 4),
                             ('coverage run -m pytest -n 4 tests/x', 4),
                             ('python -m coverage run --source=src -m pytest -n 2 tests/x', 2),
                             ('uv run -- pytest -n 3 tests/test_a.py', 3),
                             ('poetry run pytest tests/test_a.py', 1),
                             ('CI=1 pytest -n 2 tests/test_a.py', 2),
                             ('env FOO=1 pytest -n 2 tests/test_a.py', 2)):
            with self.subTest(command=command):
                self.check(command, cpu)

    def test_node_runner_path_forms(self):
        for command in ('npx vitest path/to/a.test.ts', 'npx vitest path\\to\\a.test.ts', 'pnpm exec vitest src/a.test.ts',
                        'node_modules/.bin/vitest src/a.test.ts', 'node_modules\\.bin\\jest.cmd src\\a.test.ts'):
            with self.subTest(command=command):
                self.assertEqual(self.weight(command).cpu, HALF, command)
                self.assertFalse(self.weight(command).exclusive, command)

    def test_budget_of_one_gives_one_slot_for_half(self):
        settings = Settings('slots', 1, 2.0)
        w = run_slots.infer_weight(['vitest', 'src/a.test.ts'], settings, {}, None)
        self.assertEqual((w.cpu, w.exclusive), (1, False))
        w = run_slots.infer_weight(['pytest', '-n', 'auto', 'tests/a.py'], settings, {}, None)
        self.assertEqual((w.cpu, w.exclusive, w.xdist_auto), (1, False, True))

    def test_returns_a_weight_with_the_documented_fields(self):
        w = self.weight('pytest tests/test_a.py')
        self.assertIsInstance(w, Weight)
        self.assertEqual(w._fields if hasattr(w, '_fields') else tuple(w.__dataclass_fields__),
                         ('cpu', 'ram_gb', 'exclusive', 'xdist_auto', 'reason', 'pytest'))


class FourCoreMachineTest(TempCase):
    def weight(self, command):
        with mock.patch('os.cpu_count', return_value=4):
            settings = self.load()
        return settings, run_slots.infer_weight(command.split(), settings, {}, None)

    def test_workers_equal_to_cpus_is_above_the_budget_of_three(self):
        settings, w = self.weight('pytest -n 4 tests/test_a.py')
        self.assertEqual(settings.cpu_slots, 3)
        self.assertEqual((w.cpu, w.exclusive), (3, True))

    def test_auto_is_one_slot(self):
        _, w = self.weight('pytest -n auto tests/test_a.py')
        self.assertEqual((w.cpu, w.exclusive, w.xdist_auto), (1, False, True))

    def test_targeted_vitest_is_one_slot(self):
        _, w = self.weight('vitest src/a.test.ts')
        self.assertEqual((w.cpu, w.exclusive), (1, False))


class ApplyOverridesTest(unittest.TestCase):
    def base(self):
        return Weight(1, 0.5, False, False, 'a targeted pytest run')

    def test_no_overrides_keep_the_weight(self):
        self.assertEqual(run_slots.apply_overrides(self.base(), settings=SETTINGS), self.base())

    def test_cpu_override_sets_cpu_and_default_ram(self):
        w = run_slots.apply_overrides(self.base(), cpu=6, settings=SETTINGS)
        self.assertEqual((w.cpu, w.ram_gb, w.exclusive), (6, 3.0, False))

    def test_cpu_above_budget_is_exclusive(self):
        w = run_slots.apply_overrides(self.base(), cpu=BUDGET + 1, settings=SETTINGS)
        self.assertEqual((w.cpu, w.exclusive), (BUDGET, True))
        w = run_slots.apply_overrides(self.base(), cpu=BUDGET, settings=SETTINGS)
        self.assertEqual((w.cpu, w.exclusive), (BUDGET, False))

    def test_ram_override(self):
        w = run_slots.apply_overrides(self.base(), ram=7.5, settings=SETTINGS)
        self.assertEqual((w.cpu, w.ram_gb), (1, 7.5))
        self.assertEqual(run_slots.apply_overrides(self.base(), ram=0, settings=SETTINGS).ram_gb, 0.0)

    def test_exclusive_override(self):
        w = run_slots.apply_overrides(self.base(), exclusive=True, settings=SETTINGS)
        self.assertEqual((w.cpu, w.exclusive, w.ram_gb), (BUDGET, True, 0.5 * BUDGET))
        w = run_slots.apply_overrides(self.base(), exclusive=True, ram=3, settings=SETTINGS)
        self.assertEqual((w.exclusive, w.ram_gb), (True, 3.0))

    def test_cpu_override_clears_xdist_auto(self):
        w = run_slots.apply_overrides(Weight(6, 3.0, False, True, 'x'), cpu=2, settings=SETTINGS)
        self.assertFalse(w.xdist_auto)

    def test_invalid_overrides_raise_a_clear_error(self):
        for kwargs in ({'cpu': 0}, {'cpu': -1}, {'cpu': 1.5}, {'cpu': True}, {'ram': -0.1}, {'ram': 'x'},
                       {'ram': float('inf')}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError) as caught:
                    run_slots.apply_overrides(self.base(), settings=SETTINGS, **kwargs)
                self.assertIn('--', str(caught.exception))


class UnknownCommandReasonTest(unittest.TestCase):
    def unknown(self):
        return run_slots.infer_weight(['my-script'], SETTINGS, {})

    def test_only_an_unrecognised_command_has_the_reason(self):
        reason = run_slots.UNKNOWN_COMMAND_REASON
        self.assertEqual(self.unknown().reason, reason)
        self.assertNotEqual(run_slots.infer_weight(['pytest'], SETTINGS, {}).reason, reason)  # full suite
        heavy = run_slots.infer_weight(['my-script'], SETTINGS, {'heavy_commands': ['my-script']})
        self.assertNotEqual(heavy.reason, reason)

    def test_ram_keeps_the_reason_and_cpu_or_exclusive_replace_it(self):
        reason = run_slots.UNKNOWN_COMMAND_REASON
        self.assertEqual(run_slots.apply_overrides(self.unknown(), ram=1, settings=SETTINGS).reason, reason)
        for kwargs in ({'cpu': 1}, {'cpu': BUDGET + 1}, {'exclusive': True}):
            with self.subTest(kwargs=kwargs):
                weight = run_slots.apply_overrides(self.unknown(), settings=SETTINGS, **kwargs)
                self.assertNotEqual(weight.reason, reason)


class XdistWorkersTest(TempCase):
    """Round-1 finding M2: every -n form, the ini addopts and PYTEST_ADDOPTS give the right weight; unreadable ->
    exclusive."""

    def weight(self, command, environ=None, cwd=None):
        return run_slots.infer_weight(command.split(), SETTINGS, {}, cwd or self.project, environ or {})

    def shape(self, command, **kwargs):
        w = self.weight(command, **kwargs)
        return w.cpu, w.exclusive, w.xdist_auto

    def write(self, name, text, folder=None):
        path = (folder or self.project) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def test_equals_and_cluster_forms(self):
        cases = {'pytest -n=4 tests/a.py': (4, False, False), 'pytest -n=auto tests/a.py': (HALF, False, True),
                 'pytest -xn 4 tests/a.py': (4, False, False), 'pytest -xn4 tests/a.py': (4, False, False),
                 'pytest -vxn auto tests/a.py': (HALF, False, True), 'pytest --numprocesses=auto tests/a.py':
                 (HALF, False, True), 'pytest -n 2 tests/a.py -n 3': (3, False, False),
                 'pytest -rn tests/a.py': (1, False, False), 'pytest -k -n tests/a.py': (1, False, False)}
        for command, want in cases.items():
            with self.subTest(command=command):
                self.assertEqual(self.shape(command), want, 'WRONG WORKERS for %s' % command)

    def test_an_unparseable_value_is_exclusive(self):
        for command in ('pytest -n abc tests/a.py', 'pytest tests/a.py -n', 'pytest -zn 4 tests/a.py',
                        'pytest --numprocesses', 'pytest -n=x tests/a.py'):
            with self.subTest(command=command):
                self.assertEqual(self.shape(command), (BUDGET, True, False), 'NOT EXCLUSIVE for %s' % command)

    def test_ini_addopts_of_each_file_kind(self):
        files = {'pytest.ini': '[pytest]\naddopts = -q -n 4\n',
                 '.pytest.ini': '[pytest]\naddopts = -n 4\n',
                 'tox.ini': '[tox]\nenvlist = py\n[pytest]\naddopts = -n 4\n',
                 'setup.cfg': '[metadata]\nname = x\n[tool:pytest]\naddopts =\n    -q\n    -n 4\n',
                 'pyproject.toml': '[tool.pytest.ini_options]\naddopts = "-n 4"\n'}
        for name, text in files.items():
            with self.subTest(name=name):
                path = self.write(name, text)
                self.assertEqual(self.shape('pytest tests/a.py'), (4, False, False), 'ADDOPTS IGNORED in %s' % name)
                path.unlink()

    @unittest.skipIf(sys.version_info < (3, 11), 'tomllib needs Python 3.11')
    def test_native_toml_tables(self):
        self.write('pyproject.toml', '[tool.pytest]\naddopts = ["-n", "auto"]\n')
        self.assertEqual(self.shape('pytest tests/a.py'), (HALF, False, True))
        self.write('pytest.toml', '[pytest]\naddopts = ["-n", "3"]\n')
        self.assertEqual(self.shape('pytest tests/a.py'), (3, False, False))  # pytest.toml comes first

    def test_first_matching_file_wins_and_argv_wins_over_addopts(self):
        self.write('pyproject.toml', '[tool.pytest.ini_options]\naddopts = "-n 4"\n')
        self.write('pytest.ini', '[pytest]\n')  # always matches first, no addopts
        self.assertEqual(self.shape('pytest tests/a.py'), (1, False, False))
        (self.project / 'pytest.ini').unlink()
        self.write('tox.ini', '[tox]\nenvlist = py\n')  # no [pytest]: does not match
        self.assertEqual(self.shape('pytest tests/a.py'), (4, False, False))
        self.assertEqual(self.shape('pytest -n 2 tests/a.py'), (2, False, False))

    def test_search_goes_upward_and_follows_path_arguments(self):
        self.write('pytest.ini', '[pytest]\naddopts = -n auto\n')
        sub = self.project / 'pkg' / 'tests'
        sub.mkdir(parents=True)
        self.assertEqual(self.shape('pytest test_a.py', cwd=sub), (HALF, False, True))
        elsewhere = Path(self._tmp.name) / 'elsewhere'
        elsewhere.mkdir()
        self.assertEqual(self.shape('pytest %s' % sub, cwd=elsewhere), (HALF, False, True))
        self.assertEqual(self.shape('pytest tests/a.py', cwd=elsewhere), (1, False, False))

    def test_config_file_option(self):
        other = self.write('ci.ini', '[pytest]\naddopts = -n 3\n', Path(self._tmp.name) / 'cfg')
        self.write('pytest.ini', '[pytest]\naddopts = -n 4\n')
        self.assertEqual(self.shape('pytest -c %s tests/a.py' % other), (3, False, False))

    def test_pytest_addopts_environment(self):
        self.assertEqual(self.shape('pytest tests/a.py', environ={'PYTEST_ADDOPTS': '-n auto'}), (HALF, False, True))
        self.write('pytest.ini', '[pytest]\naddopts = -n 4\n')
        self.assertEqual(self.shape('pytest tests/a.py', environ={'PYTEST_ADDOPTS': '-n 3'}), (3, False, False))
        self.assertEqual(self.shape('pytest -n 2 tests/a.py', environ={'PYTEST_ADDOPTS': '-n 3'}), (2, False, False))

    def test_unreadable_addopts_that_mention_n_are_exclusive(self):
        self.assertEqual(self.shape('pytest tests/a.py', environ={'PYTEST_ADDOPTS': '-n "auto'}), (BUDGET, True, False))
        self.assertEqual(self.shape('pytest tests/a.py', environ={'PYTEST_ADDOPTS': '-q "x'}), (1, False, False))
        self.write('tox.ini', '[pytest\naddopts = -n 4\n')
        self.assertEqual(self.shape('pytest tests/a.py'), (BUDGET, True, False), 'BROKEN INI NOT EXCLUSIVE')

    def test_pyproject_without_tomllib_is_read_by_text(self):
        self.write('pyproject.toml', '[tool.pytest.ini_options]\naddopts = "-n 4"\n')
        real_import = __import__

        def no_tomllib(name, *args, **kwargs):
            if name == 'tomllib':
                raise ImportError('no tomllib')
            return real_import(name, *args, **kwargs)

        with mock.patch('builtins.__import__', side_effect=no_tomllib):
            self.assertEqual(self.shape('pytest tests/a.py'), (BUDGET, True, False))
            self.write('pyproject.toml', '[tool.pytest.ini_options]\naddopts = "-q"\n')
            self.assertEqual(self.shape('pytest tests/a.py'), (1, False, False))
            self.write('pyproject.toml', '[tool.black]\nline-length = 120\n')  # no pytest table: does not match
            self.write('setup.cfg', '[tool:pytest]\naddopts = -n 3\n')
            self.assertEqual(self.shape('pytest tests/a.py'), (3, False, False))

    def test_pytest_flag_marks_every_pytest_run(self):
        self.assertTrue(self.weight('pytest tests/a.py').pytest)
        self.assertTrue(self.weight('pytest -n 4 tests/a.py').pytest)
        self.assertTrue(self.weight('python -m pytest -m slow tests/a.py').pytest)
        self.assertFalse(self.weight('vitest src/a.test.ts').pytest)
        w = run_slots.apply_overrides(self.weight('pytest -n auto tests/a.py'), cpu=2, settings=SETTINGS)
        self.assertTrue(w.pytest and not w.exclusive and w.cpu == 2)


class RamMarginClampTest(TempCase):
    """Round-1 finding m4: a ram_margin_gb above the total RAM is clamped with a note; unknown total: no clamp."""

    def write_user(self, margin):
        self.user_file.parent.mkdir(parents=True)
        self.user_file.write_text(json.dumps({'ram_margin_gb': margin}), encoding='utf-8')

    def test_above_total_is_clamped_with_one_note(self):
        self.write_user(50)
        s = run_slots.load_settings(self.project, home=self.home, total_ram_gb=8.0)
        self.assertEqual(s.ram_margin_gb, 8.0)
        self.assertEqual(sum('above the total RAM' in n for n in s.notes), 1)

    def test_within_total_or_unknown_total_is_kept(self):
        self.write_user(50)
        self.assertEqual(run_slots.load_settings(self.project, home=self.home).ram_margin_gb, 50.0)
        s = run_slots.load_settings(self.project, home=self.home, total_ram_gb=64.0)
        self.assertEqual((s.ram_margin_gb, s.notes), (50.0, ()))


if __name__ == '__main__':
    unittest.main()
