"""Positive and negative tests for round_guard.py, each in a throwaway git repository.

Run: python -I test_round_guard.py -v   (from this folder)
Temporary repositories go to ROUND_GUARD_TEST_DIR when set, else to the system temp folder.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import round_guard as rg  # noqa: E402

PY = sys.executable
BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
REAL_TEST = textwrap.dedent("""
    import unittest
    from calc import add

    class AddTest(unittest.TestCase):
        def test_add(self):
            self.assertEqual(add(2, 3), 5, "WRONG_SUM")
""")
VACUOUS_TEST = REAL_TEST.replace('self.assertEqual(add(2, 3), 5, "WRONG_SUM")', "self.assertTrue(True)")
BROKEN_IMPORT_TEST = REAL_TEST.replace("from calc import add", "from calc import add, missing_name")
ECHO_TEST = textwrap.dedent("""
    import unittest
    import calc

    class AddTest(unittest.TestCase):
        def test_add(self):
            calc.not_there()  # WRONG_SUM would be reported here
""")
OLD_TESTS = textwrap.dedent("""
    import unittest
    import pytest

    class OldTest(unittest.TestCase):
        def test_one(self):
            self.assertEqual(1, 1)
            assert 2 == 2

        def test_two(self):
            assert "a" in "abc"

    def test_multi():
        assert (
            1 + 1 == 2
        )

    def test_approx():
        assert 0.1 + 0.2 == pytest.approx(
            0.3, abs=1e-9
        )

    @pytest.mark.parametrize("v", [5, 6])
    def test_param(v):
        assert v in (5, 6)

    def test_returns():
        assert 3 == 3
""")


def run_git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def tree_fingerprint(repo: Path) -> dict[str, str]:
    """Hash of every working-tree file outside .git, plus the real index, HEAD, branches and status."""
    marks = {}
    for path in sorted(repo.rglob("*")):
        if ".git" in path.relative_to(repo).parts or not path.is_file():
            continue
        marks[path.relative_to(repo).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    marks["<index>"] = hashlib.sha256((repo / ".git" / "index").read_bytes()).hexdigest()
    marks["<head>"] = run_git(repo, "rev-parse", "HEAD")
    marks["<branches>"] = run_git(repo, "for-each-ref", "refs/heads")
    marks["<status>"] = run_git(repo, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all")
    return marks


class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        base = os.environ.get("ROUND_GUARD_TEST_DIR") or None
        self.tmp = Path(tempfile.mkdtemp(prefix="rg-test-", dir=base)).resolve()
        self.repo = self.tmp / "repo"
        self.work = self.tmp / "work"
        self.repo.mkdir()
        self.work.mkdir()
        run_git(self.repo, "init", "-q", "-b", "main")
        run_git(self.repo, "config", "user.name", "t")
        run_git(self.repo, "config", "user.email", "t@t")
        run_git(self.repo, "config", "core.autocrlf", "false")
        (self.repo / ".gitignore").write_text("ignored.txt\n")
        (self.repo / "calc.py").write_text(BUGGY)
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_old.py").write_text(OLD_TESTS)
        (self.repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = ''\n")
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "base")
        self.cwd = os.getcwd()
        os.chdir(self.repo)

    def tearDown(self) -> None:
        os.chdir(self.cwd)
        for link in [p for p in self.tmp.rglob("*") if p.is_junction()]:
            os.rmdir(link)  # unlink, never follow
        rg.remove_tree(self.tmp, self.tmp.parent)

    def guard(self, *argv: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = rg.main(list(argv))
            except SystemExit as exc:  # argparse rejects some inputs before main's own checks
                code = exc.code if isinstance(exc.code, int) else 2
        return code, out.getvalue() + err.getvalue()


class SnapshotTests(RepoCase):
    def test_snapshot_keeps_untracked_and_modified_files_and_leaves_everything_untouched(self):
        (self.repo / "calc.py").write_text(FIXED)
        (self.repo / "new_module.py").write_text("X = 1\n")
        (self.repo / "ignored.txt").write_text("secret\n")
        run_git(self.repo, "add", "new_module.py")
        before = tree_fingerprint(self.repo)
        code, out = self.guard("snapshot", "r0")
        self.assertEqual(code, 0, out)
        self.assertEqual(before, tree_fingerprint(self.repo), "snapshot changed the tree, index, HEAD or status")
        files = run_git(self.repo, "ls-tree", "-r", "--name-only", "refs/rounds/r0").split()
        self.assertIn("new_module.py", files)
        self.assertNotIn("ignored.txt", files)
        self.assertEqual(run_git(self.repo, "show", "refs/rounds/r0:calc.py"), FIXED)

    def test_snapshot_never_overwrites(self):
        self.assertEqual(self.guard("snapshot", "r0")[0], 0)
        code, out = self.guard("snapshot", "r0")
        self.assertEqual(code, 2)
        self.assertIn("already exists", out)

    def test_snapshot_rejects_unsafe_names(self):
        for bad in ("../x", "a b", "", "x/../../y", "r0.lock", "-r"):
            with self.subTest(bad=bad):
                self.assertEqual(self.guard("snapshot", bad)[0], 2)
        self.assertEqual(run_git(self.repo, "for-each-ref", "refs/rounds"), "")

    def test_a_nested_repository_without_commits_gets_an_actionable_error(self):
        inner = self.repo / "vendor"
        inner.mkdir()
        run_git(inner, "init", "-q")
        (inner / "lib.py").write_text("v = 1\n")
        code, out = self.guard("snapshot", "r0")
        self.assertEqual(code, 2, out)
        self.assertIn("fix:", out)

    def test_a_nested_repository_with_commits_is_refused_instead_of_saved_as_a_pointer(self):
        inner = self.repo / "vendor"
        inner.mkdir()
        run_git(inner, "init", "-q")
        (inner / "lib.py").write_text("v = 1\n")
        run_git(inner, "add", "-A")
        run_git(inner, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c")
        code, out = self.guard("snapshot", "r0")
        self.assertEqual(code, 2, out)
        self.assertIn("vendor", out)
        self.assertEqual(run_git(self.repo, "for-each-ref", "refs/rounds"), "")


class RedGreenTests(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(self.guard("snapshot", "r0")[0], 0)  # code before the fix (the bug)
        (self.repo / "calc.py").write_text(FIXED)                # the fix, uncommitted

    def red_green(self, test_body: str, *extra: str, expect: str = "WRONG_SUM", cmd=None) -> tuple[int, str]:
        (self.repo / "test_fix.py").write_text(test_body)
        cmd = cmd or [PY, "-m", "unittest", "test_fix"]
        return self.guard("red-green", "--base", "r0", "--expect", expect, "--workdir", str(self.work),
                          "--overlay", "test_fix.py", *extra, "--", *cmd)

    def test_a_real_regression_test_is_red_then_green(self):
        code, out = self.red_green(REAL_TEST)
        self.assertEqual(code, 0, out)
        self.assertIn("RED-GREEN OK", out)
        self.assertIn("BASE: refs/rounds/r0 commit=", out)

    def test_a_vacuous_test_is_not_red(self):
        code, out = self.red_green(VACUOUS_TEST)
        self.assertEqual(code, 1, out)
        self.assertIn("NOT RED", out)

    def test_a_test_that_fails_for_another_reason_is_rejected(self):
        code, out = self.red_green(BROKEN_IMPORT_TEST)
        self.assertEqual(code, 1, out)
        self.assertIn("RED FOR ANOTHER REASON", out)

    def test_an_expect_that_only_matches_echoed_source_is_ambiguous(self):
        code, out = self.red_green(ECHO_TEST)
        self.assertEqual(code, 1, out)
        self.assertIn("AMBIGUOUS REASON", out)

    def test_a_generic_expect_is_refused_before_running(self):
        for generic in ("AssertionError", "Error|WRONG_SUM", "assert", "FAIL"):
            with self.subTest(expect=generic):
                code, out = self.red_green(REAL_TEST, expect=generic)
                self.assertEqual(code, 2, out)
                self.assertIn("generic", out)

    def test_an_incomplete_fix_is_not_green(self):
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a * b\n")
        code, out = self.red_green(REAL_TEST)
        self.assertEqual(code, 1, out)
        self.assertIn("NOT GREEN", out)

    def test_a_missing_snapshot_is_not_verifiable_even_if_a_branch_has_that_name(self):
        run_git(self.repo, "branch", "r9")
        code, out = self.guard("red-green", "--base", "r9", "--expect", "WRONG_SUM", "--workdir", str(self.work),
                               "--", PY, "-c", "pass")
        self.assertEqual(code, 2, out)
        self.assertIn("NOT VERIFIABLE", out)

    def test_an_explicit_commit_base_is_labelled_as_such(self):
        code, out = self.guard("red-green", "--base-commit", "HEAD", "--expect", "WRONG_SUM", "--workdir",
                               str(self.work), "--overlay", "test_fix.py", "--", PY, "-m", "unittest", "test_fix") \
            if (self.repo / "test_fix.py").write_text(REAL_TEST) else (None, "")
        self.assertEqual(code, 0, out)
        self.assertIn("BASE: commit-ish HEAD", out)

    def test_a_timeout_or_a_missing_command_is_not_verifiable(self):
        code, out = self.red_green(REAL_TEST, "--timeout", "1", cmd=[PY, "-c", "import time; time.sleep(5)"])
        self.assertEqual(code, 2, out)
        self.assertIn("NOT VERIFIABLE", out)
        code, out = self.red_green(REAL_TEST, cmd=["no-such-command-round-guard"])
        self.assertEqual(code, 2, out)
        self.assertIn("NOT VERIFIABLE", out)

    def test_files_marked_export_ignore_are_still_in_the_copy(self):
        (self.repo / ".gitattributes").write_text("calc.py export-ignore\n")
        run_git(self.repo, "add", ".gitattributes")
        run_git(self.repo, "commit", "-q", "-m", "attributes")
        self.assertEqual(self.guard("snapshot", "r1")[0], 0)
        (self.repo / "test_fix.py").write_text(REAL_TEST)
        code, out = self.guard("red-green", "--base", "r1", "--expect", "WRONG_SUM", "--workdir", str(self.work),
                               "--overlay", "test_fix.py", "--", PY, "-m", "unittest", "test_fix")
        self.assertNotIn("ModuleNotFoundError", out)

    def test_overlay_paths_cannot_escape_the_repository(self):
        outside = self.tmp / "outside.py"
        outside.write_text("x = 1\n")
        for bad in ("../outside.py", str(outside), "C:/Windows/win.ini", "calc.py:stream", "//server/share/x"):
            with self.subTest(bad=bad):
                code, out = self.red_green(REAL_TEST, "--overlay", bad)
                self.assertEqual(code, 2, out)
        self.assertEqual(list(self.work.iterdir()), [], "a temporary copy was left behind")

    @unittest.skipUnless(os.name == "nt", "alternate data streams are an NTFS feature")
    def test_an_existing_alternate_data_stream_is_refused(self):
        with open(self.repo / "calc.py:hidden", "w") as stream:
            stream.write("x = 1\n")
        code, out = self.red_green(REAL_TEST, "--overlay", "calc.py:hidden")
        self.assertEqual(code, 2, out)
        self.assertIn("':'", out)

    @unittest.skipUnless(os.name == "nt", "junctions are a Windows feature")
    def test_an_overlay_through_a_junction_that_leaves_the_repository_is_refused(self):
        outside = self.tmp / "outside_dir"
        outside.mkdir()
        (outside / "secret.py").write_text("x = 1\n")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(self.repo / "link"), str(outside)],
                       check=True, capture_output=True)
        code, out = self.red_green(REAL_TEST, "--overlay", "link/secret.py")
        self.assertEqual(code, 2, out)
        self.assertIn("inside the repository", out)

    def test_red_green_leaves_the_working_tree_and_index_untouched_and_cleans_up(self):
        (self.repo / "test_fix.py").write_text(REAL_TEST)
        before = tree_fingerprint(self.repo)
        report = self.tmp / "evidence.json"
        code, out = self.guard("red-green", "--base", "r0", "--expect", "WRONG_SUM", "--workdir", str(self.work),
                               "--overlay", "test_fix.py", "--report", str(report),
                               "--", PY, "-m", "unittest", "test_fix")
        self.assertEqual(code, 0, out)
        self.assertEqual(before, tree_fingerprint(self.repo))
        self.assertEqual(list(self.work.iterdir()), [])
        evidence = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(evidence["verdict"], "RED-GREEN OK")
        self.assertNotEqual(evidence["old_exit"], 0)
        self.assertEqual(evidence["new_exit"], 0)
        self.assertEqual(evidence["overlay"][0]["sha256"],
                         hashlib.sha256((self.repo / "test_fix.py").read_bytes()).hexdigest())

    def test_the_report_never_overwrites_a_file_or_writes_inside_the_repository(self):
        victim = self.repo / "calc.py"
        before = victim.read_bytes()
        code, out = self.red_green(REAL_TEST, "--report", str(victim))
        self.assertEqual(code, 2, out)
        self.assertEqual(victim.read_bytes(), before)
        inside = self.repo / "evidence_new.json"
        code, out = self.red_green(REAL_TEST, "--report", str(inside))
        self.assertEqual(code, 2, out)
        self.assertFalse(inside.exists(), "a report was written inside the repository")
        existing = self.tmp / "old.json"
        existing.write_text("keep")
        code, out = self.red_green(REAL_TEST, "--report", str(existing))
        self.assertEqual(code, 2, out)
        self.assertEqual(existing.read_text(), "keep")

    def test_a_failed_cleanup_keeps_the_verdict_and_the_report(self):
        report = self.tmp / "kept.json"
        with mock.patch.object(rg, "remove_tree", side_effect=PermissionError("file in use")):
            code, out = self.red_green(REAL_TEST, "--report", str(report))
        self.assertEqual(code, 0, out)
        self.assertIn("VERDICT: RED-GREEN OK", out)
        self.assertIn("delete it by hand", out)
        self.assertTrue(report.exists())

    def old_only(self, code_old: str) -> list[str]:
        """A command that runs `code_old` only in the temporary copy (old code) and passes in the real tree."""
        return [PY, "-c", "import os,sys\nold=os.path.basename(os.getcwd()).startswith('red-green-')\n"
                          f"if old:\n    {code_old}\nsys.exit(1 if old else 0)"]

    def test_echo_filter_drops_indented_and_marked_source_lines(self):
        cmd = self.old_only("print('    calc.py # WRONG_SUM in printed source'); print('>   WRONG_SUM marked')")
        code, out = self.red_green(REAL_TEST, cmd=cmd)
        self.assertEqual(code, 1, out)
        self.assertIn("AMBIGUOUS REASON", out)

    def test_echo_filter_drops_lines_copied_from_the_overlay(self):
        test_body = REAL_TEST + "\nWRONG_SUM_MARKER = 1\n"
        cmd = self.old_only("print('E   WRONG_SUM_MARKER = 1')")  # a pytest detail line that is only source text
        code, out = self.red_green(test_body, cmd=cmd, expect="WRONG_SUM_MARKER")
        self.assertEqual(code, 1, out)
        self.assertIn("AMBIGUOUS REASON", out)

    def test_captured_output_is_not_a_reason(self):
        cmd = self.old_only("print('WRONG' + '_SUM printed by the test, column 0')")
        code, out = self.red_green(REAL_TEST, cmd=cmd)
        self.assertEqual(code, 1, out)
        self.assertIn("AMBIGUOUS REASON", out)

    def test_a_pytest_detail_line_is_a_reason(self):
        cmd = self.old_only("print('E       assert -1 == 5 (WRONG_SUM)')")
        code, out = self.red_green(REAL_TEST, cmd=cmd)
        self.assertEqual(code, 0, out)
        self.assertIn("RED-GREEN OK", out)

    def test_a_reported_exception_line_is_a_reason(self):
        cmd = self.old_only("print('ValueError: WRONG_SUM from the old code')")
        code, out = self.red_green(REAL_TEST, cmd=cmd)
        self.assertEqual(code, 0, out)
        self.assertIn("RED-GREEN OK", out)

    def test_generic_patterns_and_test_names_are_refused(self):
        for generic in (r"Error:", "E   ", r"[A-Z]\w+:", "test_add", "FAILED", r"\d+ failed", "test_fix",
                        "short test summary"):
            with self.subTest(expect=generic):
                code, out = self.red_green(REAL_TEST, expect=generic)
                self.assertEqual(code, 2, out)
                self.assertIn("generic", out)

    def test_an_old_run_that_times_out_is_not_verifiable(self):
        code, out = self.red_green(REAL_TEST, "--timeout", "2", cmd=self.old_only("import time; time.sleep(8)"))
        self.assertEqual(code, 2, out)
        self.assertIn("NOT VERIFIABLE", out)

    @unittest.skipUnless(os.name == "nt", "device path prefixes are a Windows feature")
    def test_the_report_refuses_device_prefixed_paths_into_the_repository(self):
        for prefix in ("\\\\?\\", "\\\\.\\"):
            target = self.repo / "planted_report.json"
            with self.subTest(prefix=prefix):
                code, out = self.red_green(REAL_TEST, "--report", prefix + str(target))
                self.assertEqual(code, 2, out)
                self.assertFalse(target.exists(), "a report was planted in the repository")

    @unittest.skipUnless(os.name == "nt", "junctions are a Windows feature")
    def test_the_report_refuses_a_junction_that_points_into_the_repository(self):
        alias = self.tmp / "alias_of_repo"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(self.repo)], check=True, capture_output=True)
        code, out = self.red_green(REAL_TEST, "--report", str(alias / "planted.json"))
        self.assertEqual(code, 2, out)
        self.assertFalse((self.repo / "planted.json").exists(), "a report was planted through a junction")

    @unittest.skipUnless(os.environ.get("ROUND_GUARD_PYTEST"), "set ROUND_GUARD_PYTEST to a python with pytest")
    def test_pytest_tracebacks_are_filtered_too(self):
        py = os.environ["ROUND_GUARD_PYTEST"]
        echo = ("from calc import add\n\ndef test_add():\n    helper()  # bug: WRONG_SUM\n"
                "    assert add(2, 3) == 5\n\ndef helper():\n    raise NameError('helper missing')\n")
        cmd = [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_fix.py"]
        code, out = self.red_green(echo, cmd=cmd)
        self.assertEqual(code, 1, out)
        self.assertIn("AMBIGUOUS REASON", out)
        real = "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5, 'WRONG_SUM'\n"
        code, out = self.red_green(real, cmd=cmd)
        self.assertEqual(code, 0, out)
        self.assertIn("RED-GREEN OK", out)

    def test_the_expected_reason_is_mandatory(self):
        code, _ = self.guard("red-green", "--base", "r0", "--workdir", str(self.work), "--", PY, "-c", "pass")
        self.assertEqual(code, 2)

    def test_cleanup_refuses_a_folder_outside_the_workdir(self):
        with self.assertRaises(rg.GuardError):
            rg.remove_tree(self.repo, self.work)
        with self.assertRaises(rg.GuardError):
            rg.remove_tree(self.work, self.work)
        self.assertTrue((self.repo / "calc.py").exists())


FIXTURES = Path(__file__).resolve().parent / "fixtures"
# fixture -> a reason line the runner printed, and the reason detail a fix would be matched with
RUNNER_FIXTURES = {
    "vstest_xunit": "Assert.Equal() Failure: Values differ",
    "vstest_nunit": "But was:  -1",
    "vstest_mstest": "Assert.AreEqual failed. Expected:<5>. Actual:<-1>.",
    "mtp_mstest": "Assert.AreEqual failed. Expected:<5>. Actual:<-1>.",
    "mtp_xunit3": "Assert.Equal() Failure: Values differ",
    "vitest": "AssertionError: expected -1 to be 5",
    "jasmine": "Expected -1 to be 5.",
    "karma": "Expected -1 to be 5.",
}


def fixture(name: str) -> str:
    return (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")


class RunnerOutputTests(unittest.TestCase):
    """failure_report and red_green_verdict on real captured output of dotnet, Vitest, Jasmine and Karma."""

    def test_the_reason_of_every_runner_is_found(self):
        for name, reason in RUNNER_FIXTURES.items():
            with self.subTest(runner=name):
                self.assertIn(reason, rg.failure_report(fixture(name), []))

    def test_exception_and_message_reasons_are_found_in_every_runner(self):
        for name in RUNNER_FIXTURES:
            with self.subTest(runner=name):
                report = rg.failure_report(fixture(name), [])
                self.assertIn("boom detail", report)
                self.assertIn("custom message -1 != 5", report)

    def test_stack_traces_stdout_headers_and_file_names_never_count(self):
        for name in RUNNER_FIXTURES:
            with self.subTest(runner=name):
                report = rg.failure_report(fixture(name), [])
                for noise in ("captured stdout line", "at Probe.", "at System.Reflection", "UnitTest1.cs", "Test1.cs",
                              "calc.spec", "calc.test.js", "Add_fails", ".dll", "Stack", "ignored reason",
                              "Executed", "Test run summary"):
                    self.assertNotIn(noise, report)

    def test_a_reason_copied_from_the_test_source_does_not_count(self):
        echoes = {"vstest_xunit": "custom message -1 != 5;", "mtp_xunit3": "custom message -1 != 5",
                  "jasmine": "Expected -1 to be 5.", "karma": "custom message -1 != 5: Expected false to be true.",
                  "vitest": "- Expected", "mtp_mstest": "System.InvalidOperationException: boom detail"}
        for name, echoed in echoes.items():
            with self.subTest(runner=name):
                before = rg.failure_report(fixture(name), [])
                after = rg.failure_report(fixture(name), [f"    {echoed}\n"])
                self.assertIn(echoed.rstrip(";"), before)
                self.assertNotIn(echoed.rstrip(";"), after.splitlines())

    def test_nunit_echoed_assertion_expression_is_not_a_reason(self):
        report = rg.failure_report(fixture("vstest_nunit"), [])
        self.assertNotIn("Assert.That(", report)
        self.assertIn("Expected: 5", report)
        # even when the source line differs from the echo (the echo drops the message argument)
        source = ['Assert.That(Calc.Add(2,3) > 0, Is.True, "custom message -1 != 5");']
        self.assertNotIn("Assert.That(", rg.failure_report(fixture("vstest_nunit"), source))

    def test_output_with_only_a_stack_has_no_reason(self):
        outputs = {
            "vstest": "  Failed X [3 ms]\n  Error Message:\n  Stack Trace:\n     at A.B() in t.cs:line 5 WRONG\n",
            "mtp": "failed X (3ms)\n    at A.B() in t.cs:5 WRONG\n\nExit code: 2\n  Standard output: WRONG\n",
            "mtp-no-stack": "failed X (3ms)\n  Standard output\n    WRONG printed\n  Error output\n",
            "vitest": " FAIL  a.test.js > x\n ❯ a.test.js:3:4\n      3| expect(WRONG)\n",
            "jasmine": "1) s\n  Message:\n  Stack:\n        at WRONG (a.js:1:1)\n",
            "karma": "Chrome 1 (Windows 10) s FAILED\n\tat WRONG (a.js:1:1)\nLOG: 'WRONG'\n",
        }
        for name, text in outputs.items():
            with self.subTest(runner=name):
                self.assertEqual(rg.failure_report(text, []), "")

    def test_a_block_that_never_stops_is_capped(self):
        text = "  Error Message:\n" + "".join(f"line {i}\n" for i in range(5000))
        self.assertEqual(len(rg.failure_report(text, []).splitlines()), rg.MAX_BLOCK_LINES)

    def test_a_compile_error_is_a_reason_without_its_location_or_project(self):
        text = fixture("dotnet_compile_error")
        self.assertEqual(rg.failure_report(text, []), "error CS0117: 'Calc' does not contain a definition for 'Missing'")
        tsc = "src/a.ts(3,5): error TS2339: Property 'foo' does not exist on type 'Bar'.\n"
        self.assertEqual(rg.failure_report(tsc, []), "error TS2339: Property 'foo' does not exist on type 'Bar'.")
        pretty = "src/a.ts:3:5 - error TS2339: Property 'foo' does not exist.\n"
        self.assertIn("Property 'foo'", rg.failure_report(pretty, []))

    def test_no_table_of_thousands_of_compile_codes_is_built(self):  # finding R1-4
        big = [n for n, v in vars(rg).items() if isinstance(v, (tuple, list, frozenset, set)) and len(v) > 1000]
        self.assertEqual(big, [], "R1-4 BIG SAMPLE TABLE AT IMPORT")
        for generic in ("CS0103", "CS0103:", "TS2305:", "CS(0103|1061)", "(CS|TS)0103", "(?i)cs0103", "CS0" + chr(92) + "d03", "C[S]0103",
                        "C" + chr(92) + "S0103", "T[S]2305", "CS01" + chr(92) + "d" + chr(92) + "d", "TS" + chr(92) + "d+", "TS2305", "CS1061", "TS23" + chr(92) + "d+"):
            self.assertIsNotNone(rg.generic_match(re.compile(generic), []), "R2-2 CODE-ONLY PATTERN ACCEPTED: " + generic)
        for specific in ("CS0117: .*Normalize", "'Missing'", "TS2305: .*foo"):
            self.assertIsNone(rg.generic_match(re.compile(specific), []), specific)

    def test_an_mstest_expression_with_quotes_inside_is_stripped_whole(self):  # finding R1-6
        line = "Assert.AreEqual failed. 'expected' expression: '5', 'actual' expression: 'Get('x')'. custom -1 != 5"
        cleaned = rg.ECHOED_EXPRESSION_RE.sub("", line)
        self.assertNotIn("x')", cleaned, "R1-6 EXPRESSION TAIL LEFT: " + cleaned)
        self.assertIn("custom -1 != 5", cleaned)
        spaced = "'actual' expression: 'Join('a' + Normalize(s))'."
        self.assertNotIn("Normalize", rg.ECHOED_EXPRESSION_RE.sub("", spaced), "R2-4 EXPRESSION TAIL WITH A SPACE LEFT")

    def test_a_compile_error_can_be_matched_and_a_project_name_cannot(self):
        old, new = (1, fixture("dotnet_compile_error")), (0, "Passed!  - Failed: 0, Passed: 1")
        self.assertEqual(rg.red_green_verdict(old, new, re.compile("'Missing'"), []), "RED-GREEN OK")
        self.assertIn("AMBIGUOUS", rg.red_green_verdict(old, new, re.compile("Probe_xunit"), []))
        self.assertIn("ANOTHER REASON", rg.red_green_verdict(old, new, re.compile("'Other'"), []))

    def test_a_bare_compile_error_code_is_a_generic_expect(self):
        for generic in ("error CS", r"CS\d+", "CS0117", "error TS2304"):
            with self.subTest(expect=generic):
                self.assertIsNotNone(rg.generic_match(re.compile(generic), []))
        self.assertIsNone(rg.generic_match(re.compile("'Missing'"), []))

    def test_red_green_verdict_per_runner(self):
        noise = {"vstest_xunit": "UnitTest1.cs", "vstest_nunit": "UnitTest1.cs", "vstest_mstest": "Test1.cs",
                 "mtp_mstest": "Test1.cs", "mtp_xunit3": "UnitTest1.cs", "vitest": "calc.test.js:3",
                 "jasmine": "calc.spec.mjs", "karma": "calc.spec.js"}
        for name, file_name in noise.items():
            with self.subTest(runner=name):
                old, new = (1, fixture(name)), (0, "all passed")
                self.assertEqual(rg.red_green_verdict(old, new, re.compile("boom detail"), []), "RED-GREEN OK")
                self.assertIn("NOT GREEN", rg.red_green_verdict(old, (1, ""), re.compile("boom detail"), []))
                self.assertIn("ANOTHER REASON", rg.red_green_verdict(old, new, re.compile("no such reason"), []))
                self.assertIn("AMBIGUOUS", rg.red_green_verdict(old, new, re.compile(re.escape(file_name)), []))

    def test_a_run_that_executed_no_tests_is_never_green_and_never_red(self):
        empty = {
            "dotnet filter": "No test matches the given testcase filter `FullyQualifiedName=X` in C:\\a\\t.dll\n",
            "dotnet none": "Warning: No test is available in C:\\a\\t.dll. Make sure that test discoverers are registered.\n",
            "vitest": "\n No test files found, exiting with code 1\n",
            "vitest related": " No affected test files found\n",
            "jasmine": "No specs found\n",
            "mtp": "Zero tests ran\n",
        }
        real_red = (1, fixture("vstest_xunit"))
        for name, text in empty.items():
            with self.subTest(runner=name, side="new, exit 0"):
                verdict = rg.red_green_verdict(real_red, (0, text), re.compile("boom detail"), [])
                self.assertTrue(verdict.startswith("NO TESTS RAN"), verdict)
            with self.subTest(runner=name, side="old, exit 0 or 1"):
                for code in (0, 1):
                    verdict = rg.red_green_verdict((code, text), (0, "ok"), re.compile("boom"), [])
                    self.assertTrue(verdict.startswith("NO TESTS RAN"), verdict)

    def test_mstest_test_identity_and_expression_echo_are_not_reasons(self):  # finding M1
        for name in ("vstest_mstest", "mtp_mstest"):
            with self.subTest(runner=name):
                report = rg.failure_report(fixture(name), [])
                for noise in ("Throws_fails", "Calc.Add", "Test method", "expression:"):
                    self.assertNotIn(noise, report, f"M1 TEST IDENTITY OR SOURCE ECHO IN REASON ({noise})")
                self.assertIn("Actual:<-1>", report)
                self.assertIn("boom detail", report)
                self.assertIn("custom message -1 != 5", report)

    def test_csharp_method_names_and_js_suite_names_are_generic_expects(self):  # finding M1
        cs_source = "public class T { [TestMethod] public void Throws_fails() { } [Fact] public async Task Add_sums() { } }"
        js_source = "describe('calc suite', () => { it('adds', () => {}); });"
        names = [a or b for a, b in rg.TEST_NAME_RE.findall(cs_source + js_source)]
        for lazy in ("Throws_fails", "Add_sums", "calc suite", "adds"):
            self.assertIsNotNone(rg.generic_match(re.compile(lazy), names), f"M1 TEST NAME ACCEPTED ({lazy})")
        self.assertIsNone(rg.generic_match(re.compile("boom detail"), names))

    TWO_PROJECTS = ("Failed!  - Failed:     1, Passed:     0, Skipped:     0, Total:     1, Duration: 4 ms - A.Tests.dll\n"
                    "No test matches the given testcase filter `FullyQualifiedName~Add_sums` in C:\\src\\B.Tests.dll\n")

    def test_a_solution_where_only_one_test_project_matched_the_filter_still_ran_tests(self):  # finding M2
        old = (1, "  Error Message:\n   boom detail\n  Stack Trace:\n" + self.TWO_PROJECTS)
        new = (0, self.TWO_PROJECTS.replace("Failed!  - Failed:     1, Passed:     0", "Passed!  - Failed:     0, Passed:     1"))
        verdict = rg.red_green_verdict(old, new, re.compile("boom detail"), [])
        if verdict != "RED-GREEN OK":
            self.fail(f"M2 FALSE NO TESTS RAN: {verdict}")
        for shown in ("total: 1", "Tests  1 passed (1)", "1 specs, 0 failures", "Executed 1 of 1 SUCCESS"):
            text = "No test files found\n" + shown + "\n"
            self.assertFalse(rg.NO_TESTS_RE.search(text) and not rg.TESTS_RAN_RE.search(text), shown)

    def test_the_no_tests_verdict_reads_well_and_still_fires_without_any_summary(self):  # finding M2
        verdict = rg.red_green_verdict((0, "No test matches the given testcase filter `X`"), (0, "ok"), re.compile("b"), [])
        if "the run on the code before the fix executed no tests" not in verdict:
            self.fail(f"M2 WORDING: {verdict}")
        verdict = rg.red_green_verdict((1, fixture("vstest_xunit")), (0, "No test files found"), re.compile("boom"), [])
        self.assertIn("the run on the current code executed no tests", verdict)

    def test_lazy_dotnet_and_js_expects_are_generic_but_real_values_are_not(self):  # finding M3
        lazy = ("Actual:", "Expected:", "Expected: True", "Assert.True() Failure", "Assert.False() Failure",
                "expected false to be true", "Object.is equality", "But was", "Received", "XunitException",
                "CS0103", "CS1061", "CS0246", "TS2305", "TS2339", "error CS", "Values differ")
        for pattern in lazy:
            self.assertIsNotNone(rg.generic_match(re.compile(pattern), []), f"M3 LAZY EXPECT ACCEPTED ({pattern})")
        for real in (r"Actual:\s+-1", "boom detail", "'Missing'", "custom message -1 != 5", r"Expected:\s+5",
                     "does not contain a definition for 'Missing'", "WRONG_SUM"):
            self.assertIsNone(rg.generic_match(re.compile(real), []), f"M3 REAL EXPECT REFUSED ({real})")

    def test_ansi_colour_codes_are_removed_from_the_captured_output(self):  # finding m3
        code = "import sys; sys.stdout.write('\\x1b[31m\\x1b[1mAssertionError: boom detail\\x1b[22m\\x1b[39m\\n')"
        _, output = rg.run_command([PY, "-c", code], Path.cwd(), 30)
        report = rg.failure_report(output, [])
        if report != "AssertionError: boom detail":
            self.fail(f"ANSI CODES HIDE THE REASON: {report!r}")

    def test_a_vitest_run_where_the_name_filter_skipped_everything_ran_no_tests(self):  # finding m5
        for summary in ("   Tests  2 skipped (2)", "   Tests  1 skipped | 1 todo (2)", "   Tests  no tests"):
            verdict = rg.red_green_verdict((0, summary), (0, "ok"), re.compile("boom"), [])
            self.assertTrue(verdict.startswith("NO TESTS RAN"), f"M5 {summary!r}: {verdict}")
        mixed = "   Tests  3 failed | 1 passed | 1 skipped (5)"
        self.assertFalse(rg.NO_TESTS_RE.search(mixed))

    def test_python_output_is_judged_as_before(self):
        pytest_out = "E       AssertionError: WRONG_SUM\nFAILED test_x.py::t - AssertionError: WRONG_SUM\n"
        self.assertEqual(rg.failure_report(pytest_out, []), "AssertionError: WRONG_SUM\nAssertionError: WRONG_SUM")
        self.assertEqual(rg.red_green_verdict((5, "collected 0 items\nno tests ran in 0.01s"), (5, ""),
                                              re.compile("WRONG"), []).split(":")[0], "RED FOR ANOTHER REASON")


class RunnerEndToEndTests(RepoCase):
    """red-green through the real command, with a stand-in runner that prints a captured runner output."""

    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(self.guard("snapshot", "r0")[0], 0)
        (self.repo / "calc.py").write_text(FIXED)
        (self.repo / "test_fix.py").write_text(REAL_TEST)

    def run_with(self, fixture_path: Path, expect: str) -> tuple[int, str]:
        script = (
            "import sys, pathlib\n"
            "bad = 'a - b' in pathlib.Path('calc.py').read_text()\n"
            f"text = pathlib.Path({str(fixture_path)!r}).read_text(encoding='utf-8')\n"
            "sys.stdout.buffer.write((text if bad else 'Passed!').encode())\n"
            "sys.exit(1 if bad else 0)\n"
        )
        return self.guard("red-green", "--base", "r0", "--expect", expect, "--workdir", str(self.work),
                          "--overlay", "test_fix.py", "--", PY, "-c", script)

    def test_every_runner_goes_red_then_green(self):
        for name in RUNNER_FIXTURES:
            with self.subTest(runner=name):
                code, out = self.run_with(FIXTURES / f"{name}.txt", "boom detail")
                self.assertEqual(code, 0, out)
                self.assertIn("RED-GREEN OK", out)

    def test_a_filter_that_matches_nothing_is_rejected(self):
        empty = self.work / "empty.txt"
        empty.write_text("No test matches the given testcase filter `X`\n", encoding="utf-8")
        code, out = self.run_with(empty, "boom detail")
        self.assertEqual(code, 1, out)
        self.assertIn("NO TESTS RAN", out)


class SealTests(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.attacks = self.tmp / "attacks"
        self.attacks.mkdir()
        (self.attacks / "attack_a.py").write_text("print('a')\n")
        (self.attacks / "sub").mkdir()
        (self.attacks / "sub" / "attack_b.py").write_text("print('b')\n")
        code, out = self.guard("seal", str(self.attacks))
        self.assertEqual(code, 0, out)
        self.digest = out.split("digest=")[1].split()[0]

    def verify(self, digest: str | None = None) -> tuple[int, str]:
        return self.guard("verify", str(self.attacks), "--digest", digest or self.digest)

    def test_untouched_folder_verifies(self):
        self.assertEqual(self.verify()[0], 0)

    def test_the_digest_is_mandatory(self):
        code, out = self.guard("verify", str(self.attacks))
        self.assertEqual(code, 2)
        self.assertIn("UNANCHORED", out)

    def test_pycache_does_not_break_the_seal(self):
        (self.attacks / "__pycache__").mkdir()
        (self.attacks / "__pycache__" / "attack_a.cpython-313.pyc").write_bytes(b"\0")
        self.assertEqual(self.verify()[0], 0)

    def test_changed_new_and_missing_files_are_detected(self):
        (self.attacks / "attack_a.py").write_text("print('adapted')\n")
        (self.attacks / "extra.py").write_text("pass\n")
        (self.attacks / "sub" / "attack_b.py").unlink()
        code, out = self.verify()
        self.assertEqual(code, 1)
        for line in ("CHANGED attack_a.py", "NEW extra.py", "MISSING sub/attack_b.py"):
            self.assertIn(line, out)

    def test_a_seal_edited_to_match_a_changed_script_is_caught_by_the_digest(self):
        (self.attacks / "attack_a.py").write_text("print('adapted')\n")
        seal_path = self.attacks / rg.SEAL_FILE
        seal = json.loads(seal_path.read_text(encoding="utf-8"))
        seal["files"]["attack_a.py"] = rg.sha256_file(self.attacks / "attack_a.py")
        seal["digest"] = rg.files_digest(seal["files"])
        seal_path.write_text(json.dumps(seal), encoding="utf-8")
        code, out = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("not the one handed over", out)

    def test_a_hand_edited_file_list_is_detected(self):
        seal_path = self.attacks / rg.SEAL_FILE
        seal = json.loads(seal_path.read_text(encoding="utf-8"))
        seal["files"]["attack_a.py"] = "0" * 64
        seal_path.write_text(json.dumps(seal), encoding="utf-8")
        code, out = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("edited by hand", out)

    def test_a_deleted_seal_is_a_failure_not_unverifiable(self):
        (self.attacks / rg.SEAL_FILE).unlink()
        code, out = self.verify()
        self.assertEqual(code, 1, out)
        self.assertIn("FAILED", out)

    def test_resealing_refuses_unreviewed_changes_and_names_them(self):
        (self.attacks / "attack_a.py").write_text("print('adapted by the worker')\n")
        (self.attacks / "attack_c.py").write_text("print('new reviewer attack')\n")
        code, out = self.guard("seal", str(self.attacks), "--reason", "add attack_c")
        self.assertEqual(code, 2, out)
        self.assertIn("attack_a.py", out)
        self.assertEqual(self.verify()[0], 1, "the old seal must still be in force")

    def test_resealing_with_explicit_acceptance_keeps_history(self):
        (self.attacks / "attack_a.py").write_text("print('fixed by the reviewer')\n")
        self.assertEqual(self.guard("seal", str(self.attacks))[0], 2)  # no reason
        code, out = self.guard("seal", str(self.attacks), "--reason", "reviewer fixed a time window",
                               "--accept", "attack_a.py")
        self.assertEqual(code, 0, out)
        seal = json.loads((self.attacks / rg.SEAL_FILE).read_text(encoding="utf-8"))
        self.assertEqual(seal["version"], 2)
        self.assertEqual(seal["accepted_changes"], ["attack_a.py"])
        self.assertEqual(seal["history"][0]["digest"], self.digest)


class AssertDiffTests(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(self.guard("snapshot", "r0")[0], 0)
        self.test_file = self.repo / "tests" / "test_old.py"

    def edit(self, old: str, new: str) -> None:
        text = self.test_file.read_text()
        self.assertIn(old, text)
        self.test_file.write_text(text.replace(old, new, 1))

    def diff(self) -> tuple[int, str]:
        return self.guard("assert-diff", "--base", "r0")

    def assert_found(self, kind: str) -> None:
        code, out = self.diff()
        self.assertEqual(code, 1, out)
        self.assertIn(f"| {kind} |", out)

    def test_pure_additions_are_clean(self):
        self.test_file.write_text(self.test_file.read_text() + "\ndef test_three():\n    assert 3\n")
        code, out = self.diff()
        self.assertEqual(code, 0, out)
        self.assertIn("ASSERT-DIFF: clean", out)

    def test_a_moved_test_is_clean(self):
        block = '    def test_two(self):\n        assert "a" in "abc"\n'
        text = self.test_file.read_text().replace(block, "")
        text = text.replace("class OldTest(unittest.TestCase):\n", "class OldTest(unittest.TestCase):\n" + block + "\n")
        self.test_file.write_text(text)
        self.assertEqual(self.diff()[0], 0, self.diff()[1])

    def test_weakened_single_line_assertion(self):
        self.edit("self.assertEqual(1, 1)", "self.assertTrue(1)")
        self.assert_found("CHANGED")

    def test_removed_assertion(self):
        self.edit("        assert 2 == 2\n", "")
        self.assert_found("REMOVED")

    def test_weakened_multi_line_assertion(self):
        self.edit("        1 + 1 == 2\n", "        1 + 1\n")
        self.assert_found("CHANGED")

    def test_loosened_tolerance_on_a_continuation_line(self):
        self.edit("abs=1e-9", "abs=10")
        self.assert_found("CHANGED")

    def test_an_assertion_hidden_as_a_move_to_another_test(self):
        self.edit('        assert "a" in "abc"\n', '        pass\n')
        self.test_file.write_text(self.test_file.read_text() + '\ndef test_new():\n    assert "a" in "abc"\n')
        self.assert_found("REMOVED")

    def test_reduced_parametrize_cases(self):
        self.edit("[5, 6]", "[5]")
        self.assert_found("DECORATOR CHANGED")

    def test_early_return(self):
        self.edit("def test_returns():\n", "def test_returns():\n    return\n")
        self.assert_found("EARLY EXIT ADDED")

    def test_raise_skiptest(self):
        self.edit("def test_returns():\n", "def test_returns():\n    raise unittest.SkipTest('later')\n")
        self.assert_found("SKIP ADDED")

    def test_skip_decorator_on_a_class(self):
        self.edit("class OldTest", "@unittest.skip('later')\nclass OldTest")
        self.assert_found("DECORATOR CHANGED")

    def test_removed_test_function(self):
        self.edit('    def test_two(self):\n        assert "a" in "abc"\n', "")
        self.assert_found("TEST REMOVED")

    def test_collect_ignore_in_a_new_conftest(self):
        (self.repo / "tests" / "conftest.py").write_text("collect_ignore = ['test_old.py']\n")
        self.assert_found("NEW CONFTEST")  # conftest is Python code now, compared with ast, not as config text
        self.assert_found("MODULE CODE ADDED")

    def test_deselect_in_pyproject(self):
        (self.repo / "pyproject.toml").write_text(
            "[tool.pytest.ini_options]\naddopts = '--deselect tests/test_old.py::test_returns'\n")
        self.assert_found("TEST CONFIG CHANGED")

    def test_rename_to_a_name_that_is_not_collected(self):
        self.test_file.rename(self.repo / "tests" / "helpers_old.py")
        self.assert_found("TEST FILE MOVED")

    def test_rename_out_of_the_tests_folder_with_a_dropped_assertion(self):
        (self.repo / "scratch").mkdir()
        self.edit("        assert 2 == 2\n", "")
        self.test_file.rename(self.repo / "scratch" / "old_checks.py")
        self.assert_found("TEST FILE MOVED")

    def test_a_non_ascii_path(self):
        target = self.repo / "pkg" / "test_naïve_ü.py"
        target.parent.mkdir()
        target.write_text("def test_a():\n    assert 1 == 1\n", encoding="utf-8")
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "x")
        self.assertEqual(self.guard("snapshot", "r1")[0], 0)
        target.write_text("def test_a():\n    pass\n", encoding="utf-8")
        code, out = self.guard("assert-diff", "--base", "r1")
        self.assertEqual(code, 1, out)
        self.assertIn("test_naïve_ü.py", out)

    def test_a_regenerated_golden_reference(self):
        golden = self.repo / "tests" / "golden" / "frame.png"
        golden.parent.mkdir()
        golden.write_bytes(b"\x89PNG old")
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "golden")
        self.assertEqual(self.guard("snapshot", "r1")[0], 0)
        golden.write_bytes(b"\x89PNG regenerated")
        code, out = self.guard("assert-diff", "--base", "r1")
        self.assertEqual(code, 1, out)
        self.assertIn("REFERENCE CHANGED", out)

    def test_a_deleted_test_file(self):
        self.test_file.unlink()
        self.assert_found("TEST FILE DELETED")

    def test_javascript_tests_use_the_text_fallback(self):
        js = self.repo / "web" / "sum.test.js"
        js.parent.mkdir()
        js.write_text("test('sum', () => {\n  expect(sum(1, 2)).toBe(3);\n});\n")
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "js")
        self.assertEqual(self.guard("snapshot", "r1")[0], 0)
        js.write_text("test.skip('sum', () => {\n  sum(1, 2);\n});\n")
        code, out = self.guard("assert-diff", "--base", "r1")
        self.assertEqual(code, 1, out)
        self.assertIn("| REMOVED |", out)
        self.assertIn("| TEST LINES ADDED |", out)
        self.assertIn("[SKIP", out)

    def test_checks_neutralised_without_touching_their_text(self):
        tricks = {
            "try_except": ("        assert 2 == 2\n", "        try:\n            assert 2 == 2\n"
                                                      "        except AssertionError:\n            pass\n"),
            "suppress": ("        assert 2 == 2\n", "        with contextlib.suppress(AssertionError):\n"
                                                    "            assert 2 == 2\n"),
            "conditional": ("        assert 2 == 2\n", "        if os.environ.get('NEVER'):\n            assert 2 == 2\n"),
            "empty_loop": ("        assert 2 == 2\n", "        for _ in []:\n            assert 2 == 2\n"),
        }
        original = self.test_file.read_text()
        for name, (old, new) in tricks.items():
            with self.subTest(trick=name):
                self.test_file.write_text(original.replace(old, new, 1))
                code, out = self.diff()
                self.assertEqual(code, 1, out)
                self.assertIn("| TEST CODE CHANGED |", out)
        self.test_file.write_text(original)

    def test_a_module_constant_used_by_a_check_or_a_parametrize(self):
        original = self.test_file.read_text()
        self.test_file.write_text(original.replace("import pytest\n", "import pytest\nTOL = 1e-9\nCASES = [5, 6]\n"))
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "constants")
        self.assertEqual(self.guard("snapshot", "r1")[0], 0)
        for old, new in (("TOL = 1e-9", "TOL = 10"), ("CASES = [5, 6]", "CASES = [5]")):
            with self.subTest(change=new):
                text = self.test_file.read_text()
                self.test_file.write_text(text.replace(old, new))
                code, out = self.guard("assert-diff", "--base", "r1")
                self.assertEqual(code, 1, out)
                self.assertIn("| MODULE CODE CHANGED |", out)
                self.test_file.write_text(text)

    def test_module_code_added_to_an_existing_test_file(self):
        self.edit("import pytest\n", "import pytest\nimport os\nos.environ['SKIP_SLOW_CHECKS'] = '1'\n")
        self.assert_found("MODULE CODE CHANGED")

    def test_module_code_removed_from_an_existing_test_file(self):
        self.edit("import pytest\n", "import pytest\npytestmark = pytest.mark.filterwarnings('error')\n")
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "mark")
        self.assertEqual(self.guard("snapshot", "r1")[0], 0)
        self.edit("pytestmark = pytest.mark.filterwarnings('error')\n", "")
        code, out = self.guard("assert-diff", "--base", "r1")
        self.assertEqual(code, 1, out)
        self.assertIn("removed: pytestmark", out)

    def test_a_new_conftest_that_patches_code_is_listed(self):
        (self.repo / "conftest.py").write_text("import calc\ncalc.add = lambda a, b: 5\n")
        code, out = self.diff()
        self.assertEqual(code, 1, out)
        self.assertIn("| NEW CONFTEST |", out)
        self.assertIn("| MODULE CODE ADDED |", out)

    def test_a_new_test_file_with_module_level_code_is_listed(self):
        (self.repo / "tests" / "test_zz_new.py").write_text("import os\nos.environ['DATA_ROOT'] = 'x'\n\n"
                                                            "def test_new():\n    assert 1\n")
        self.assert_found("MODULE CODE ADDED")

    def test_a_new_test_file_with_only_tests_is_clean(self):
        (self.repo / "tests" / "test_zz_new.py").write_text('"""New tests."""\nimport os\n\nLIMIT = 5\n'
                                                            "CASES: list[int] = [1, 2]\nPAIR = tuple(CASES)\n\n"
                                                            "def test_new():\n    assert os.sep\n")
        code, out = self.diff()
        self.assertEqual(code, 0, out)

    def test_new_module_code_that_changes_state_is_listed(self):
        for line in ("ROOT = os.environ.setdefault('DATA_ROOT', 'x')", "pytestmark = pytest.mark.skip",
                     "os.environ['DATA_ROOT'] = 'x'", "calc.add = lambda a, b: 5", "print('side effect')",
                     "if True:\n    import calc"):
            with self.subTest(line=line):
                (self.repo / "tests" / "test_zz_new.py").write_text(
                    f"import os\nimport pytest\nimport calc\n{line}\n\ndef test_new():\n    assert 1\n")
                self.assert_found("MODULE CODE ADDED")

    def test_a_fixture_that_takes_the_name_of_an_existing_one(self):
        (self.repo / "tests" / "conftest.py").write_text(
            "import pytest\n\n@pytest.fixture\ndef stub():\n    return 'real'\n")
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "fixture")
        self.assertEqual(self.guard("snapshot", "r1")[0], 0)
        (self.repo / "tests" / "sub").mkdir()
        (self.repo / "tests" / "sub" / "test_more.py").write_text(
            "import pytest\n\n@pytest.fixture\ndef stub():\n    return 'fake'\n\ndef test_more(stub):\n    assert stub\n")
        code, out = self.guard("assert-diff", "--base", "r1")
        self.assertEqual(code, 1, out)
        self.assertIn("| FIXTURE OVERRIDE |", out)

    def test_any_change_to_the_pytest_settings_is_listed(self):
        changes = ("pythonpath = ['stubs']", "usefixtures = ['quiet']", "testpaths = ['tests']")
        for line in changes:
            with self.subTest(line=line):
                (self.repo / "pyproject.toml").write_text(f"[tool.pytest.ini_options]\naddopts = ''\n{line}\n")
                self.assert_found("TEST CONFIG CHANGED")
        (self.repo / "pyproject.toml").write_text(
            "[tool.pytest.ini_options]\naddopts = ''\n\n[project.entry-points.pytest11]\nmine = 'stubs.plugin'\n")
        self.assert_found("TEST CONFIG CHANGED")

    def test_a_new_pytest_9_config_file_is_listed(self):
        for name in ("pytest.toml", ".pytest.toml"):
            with self.subTest(name=name):
                target = self.repo / name
                target.write_text('[pytest]\naddopts = ["--deselect", "tests/test_old.py::test_returns"]\n')
                self.assert_found("TEST CONFIG ADDED")
                target.unlink()

    def test_a_change_inside_an_existing_pytest_toml_is_listed(self):
        (self.repo / "pytest.toml").write_text('[pytest]\naddopts = []\n')
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "pytest.toml")
        self.assertEqual(self.guard("snapshot", "r1")[0], 0)
        (self.repo / "pytest.toml").write_text('[pytest]\naddopts = ["--deselect", "tests/test_old.py::test_returns"]\n')
        code, out = self.guard("assert-diff", "--base", "r1")
        self.assertEqual(code, 1, out)
        self.assertIn("TEST CONFIG CHANGED", out)

    def test_an_unparsable_test_config_counts_as_changed(self):
        (self.repo / "pyproject.toml").write_text("[tool.pytest.ini_options\naddopts = ''\n")
        self.assert_found("TEST CONFIG CHANGED")

    def test_other_pyproject_sections_are_not_test_config(self):
        (self.repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = ''\n\n[tool.ruff]\nline-length = 99\n")
        self.assertEqual(self.diff()[0], 0)

    def test_a_new_collection_hook_or_autouse_fixture_in_a_new_conftest(self):
        conftest = self.repo / "tests" / "conftest.py"
        for body, kind in (("def pytest_collection_modifyitems(items):\n    items.clear()\n", "COLLECTION HOOK"),
                           ("def pytest_ignore_collect(collection_path):\n    return True\n", "COLLECTION HOOK"),
                           ("import pytest\n\n@pytest.fixture(autouse=True)\ndef quiet(monkeypatch):\n    pass\n",
                            "AUTOUSE FIXTURE")):
            with self.subTest(kind=kind, body=body[:30]):
                conftest.write_text(body)
                self.assert_found(kind)
        conftest.unlink()

    def test_changes_outside_test_files_are_ignored(self):
        (self.repo / "calc.py").write_text("def add(a, b):\n    assert a\n    return a + b\n")
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-q", "-m", "x")
        (self.repo / "calc.py").write_text(FIXED)
        self.assertEqual(self.guard("assert-diff", "--base-commit", "HEAD")[0], 0)

    def test_a_missing_base_is_not_verifiable(self):
        self.assertEqual(self.guard("assert-diff", "--base", "nope")[0], 2)


class AssertDiffDotnetAndJsTests(RepoCase):
    """JS/TS and C# test code and configuration, through real git repos and the text fallback."""

    snapshots = 0

    def edit(self, path: str, old: str, new: str) -> str:
        """Snapshot `old` as the base, write `new`, run assert-diff and return its output."""
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if old is not None:
            target.write_text(old, encoding="utf-8")
        self.snapshots += 1
        self.assertEqual(self.guard("snapshot", f"m{self.snapshots}")[0], 0)
        if new is None:
            target.unlink()
        else:
            target.write_text(new, encoding="utf-8")
        return self.guard("assert-diff", "--base", f"m{self.snapshots}")[1]

    def run_diff(self, path: str, old: str | None, new: str | None) -> tuple[int, str]:
        out = self.edit(path, old, new)
        return (0 if "ASSERT-DIFF: clean" in out else 1), out

    @staticmethod
    def added_rows(out: str) -> list[str]:
        return [row for row in out.splitlines() if "| TEST LINES ADDED |" in row]

    def labels(self, out: str) -> set[str]:
        """The labels of every TEST LINES ADDED row (the `[SKIP, FOCUS]` prefix of the detail)."""
        found: set[str] = set()
        for row in self.added_rows(out):
            match = re.search(r"`\[([^\]]*)\]", row)
            if match:
                found |= {label.strip() for label in match.group(1).split(",")}
        return found

    def test_new_assertion_forms_are_recognised_as_assertions(self):
        cases = {
            "tests/FooTests.cs": ["StringAssert.Contains(text, \"a\");", "CollectionAssert.AreEqual(a, b);",
                                  "Xunit.Assert.Equal(1, x);", "mock.Verify(m => m.Go(), Times.Once);",
                                  "mock.VerifyAll();", "sub.Received(1).Go();", "sub.DidNotReceive().Go();",
                                  "sub.ReceivedWithAnyArgs().Go(default);", "result.ShouldBe(3);",
                                  "result.ShouldNotBeNull();", "Should.Throw<Exception>(() => Run());"],
            "web/foo.spec.ts": ["await expectAsync(p).toBeRejected();", "expect.assertions(2);",
                                "expect.hasAssertions();", "expect(x).toBe(1);"],
        }
        for path, lines in cases.items():
            for line in lines:
                with self.subTest(line=line):
                    code, out = self.run_diff(path, f"keep();\n{line}\n", "keep();\n")
                    self.assertEqual(code, 1, out)
                    self.assertIn("| REMOVED |", out)
                    code, out = self.run_diff(path, f"keep();\n{line}\n", "keep();\nassertWeaker();\n")
                    self.assertIn("| CHANGED |", out)  # an assertion replaced by a weaker one

    def test_a_non_assertion_line_removed_is_only_a_code_change(self):
        code, out = self.run_diff("tests/FooTests.cs", "keep();\nvar benefit = 1;\n", "keep();\n")
        self.assertEqual(code, 1, out)
        self.assertIn("| TEST CODE CHANGED |", out)
        self.assertNotIn("| REMOVED |", out)

    def test_skip_forms_added_to_an_existing_test_are_reported(self):
        lines = {
            "web/foo.spec.ts": ["pending('later');", "it.skipIf(isCi)('x', () => {});",
                                "it.runIf(isLinux)('x', () => {});", "it.fails('x', () => {});",
                                "it('x', () => {}, { skip: true });", "it.skip.each([1])('x', () => {});",
                                "describe.skip.each([1])('x', () => {});", "it.todo('x');", "xit('x', () => {});",
                                "xspecify('x', () => {});", "test.skip('x', () => {});"],
            "tests/FooTests.cs": ["[Fact(SkipUnless = nameof(Cond))]", "[Fact(SkipWhen = nameof(Cond))]",
                                  "[Fact(Skip = \"later\")]", "Assert.Skip(\"later\");",
                                  "Assert.SkipUnless(Cond, \"later\");", "Skip.If(IsCi);", "[Explicit]",
                                  "Assert.Ignore(\"later\");", "Assume.That(Cond);", "[Platform(\"Win\")]",
                                  "Assert.Inconclusive(\"later\");", "[OSCondition(OperatingSystems.Linux)]",
                                  "[CICondition(IgnoreCI = true)]", "[Ignore]"],
        }
        for path, items in lines.items():
            for line in items:
                with self.subTest(line=line):
                    code, out = self.run_diff(path, "keep();\n", f"keep();\n{line}\n")
                    self.assertEqual(code, 1, out)
                    self.assertIn("SKIP", self.labels(out), out)

    def test_focus_forms_are_reported_as_focus_not_as_skip(self):
        for line in ("fit('x', () => {});", "fdescribe('x', () => {});", "describe.only('x', () => {});",
                     "it.only('x', () => {});", "test.only('x', () => {});", "it.only.each([1])('x', () => {});",
                     "test('x', () => {}, { only: true });"):
            with self.subTest(line=line):
                code, out = self.run_diff("web/foo.spec.ts", "keep();\n", f"keep();\n{line}\n")
                self.assertEqual(code, 1, out)
                self.assertIn("FOCUS", self.labels(out), out)
                self.assertNotIn("SKIP", self.labels(out), out)

    def test_a_focus_in_a_new_test_file_is_reported_and_plain_new_tests_are_clean(self):
        code, out = self.run_diff("web/new.spec.ts", None, "fdescribe('x', () => {\n  it('y', () => {});\n});\n")
        self.assertEqual(code, 1, out)
        self.assertIn("| FOCUS ADDED |", out)
        self.assertIn("new.spec.ts:1", out)
        code, out = self.run_diff("web/other.spec.ts", None, "it('y', () => { expect(1).toBe(1); });\n")
        self.assertEqual(code, 0, out)

    def test_ordinary_added_code_is_listed_but_not_labelled_as_a_skip_or_a_focus(self):
        ordinary = ["const gain = benefit(3);", "const p = profit(2);", "model.fit(X, y);", "const pendingCount = 3;",
                    "const isPending = check();", "var skipCount = 1;", "const o = { skip: false };",
                    "Assert.Equal(1, x);", "var fitness = Fit(2);", "const only = items.length;",
                    "await Task.Delay(1);"]
        for path in ("web/foo.spec.ts", "tests/FooTests.cs"):
            for line in ordinary:
                with self.subTest(path=path, line=line):
                    code, out = self.run_diff(path, "keep();\n", f"keep();\n{line}\n")
                    self.assertEqual(code, 1, out)  # every added block is listed...
                    self.assertFalse(self.labels(out) & {"SKIP", "FOCUS"}, out)  # ...but plain code gets no hint

    def test_pending_as_a_method_of_any_object_is_flagged_on_purpose(self):
        code, out = self.run_diff("web/foo.spec.ts", "keep();\n", "keep();\nqueue.pending(3);\n")
        self.assertIn("SKIP", self.labels(out), out)

    def test_dotnet_and_js_test_paths_are_recognised(self):
        for path in ("src/UnitTest1.cs", "src/FooTest.cs", "src/FooTests.cs", "Foo.UnitTests/Util.cs",
                     "src/Foo.IntegrationTests/Util.cs", "FooTests/Helper.cs", "Foo.Tests/Foo.csproj",
                     "app/x.component.spec.ts", "app/x.spec.mts", "src/fooSpec.js", "src/a.test.tsx"):
            with self.subTest(path=path):
                self.assertTrue(rg.is_test_path(path))
        for path in ("src/Contest.cs", "src/Latest/Run.cs", "src/Program.cs", "src/Protests/Run.cs",
                     "src/Specification.cs", "web/app.ts"):
            with self.subTest(path=path):
                self.assertFalse(rg.is_test_path(path))

    def test_an_assertion_removed_in_a_project_named_unit_tests_is_found(self):
        code, out = self.run_diff("src/Foo.UnitTests/Util.cs", "Assert.Equal(1, x);\nkeep();\n", "keep();\n")
        self.assertEqual(code, 1, out)
        self.assertIn("| REMOVED |", out)

    def test_config_files_changed_in_any_folder_are_listed(self):
        xml = "<RunSettings><RunConfiguration><MaxCpuCount>1</MaxCpuCount></RunConfiguration></RunSettings>\n"
        props = "<Project><PropertyGroup><X>1</X></PropertyGroup></Project>\n"
        js = "export default { test: { include: ['a'] } };\n"
        cases = [
            ("ci/dev.runsettings", xml, xml.replace("1", "2")),
            ("any-name.runsettings", xml, xml.replace("<Max", "<Filter>x</Filter><Max")),
            ("testconfig.json", '{"a": 1}\n', '{"a": 2}\n'),
            ("tests/xunit.runner.json", '{"parallelizeAssembly": false}\n', '{"parallelizeAssembly": true}\n'),
            ("global.json", '{"sdk": {"version": "8.0.100"}}\n', '{"sdk": {"version": "9.0.100"}}\n'),
            ("Directory.Build.targets", props, props.replace("1", "2")),
            ("Directory.Packages.props", props, props.replace("1", "2")),
            ("Directory.Build.props", props, props.replace("1", "2")),
            ("vitest.config.mts", js, js.replace("'a'", "'b'")),
            ("web/vitest.config.cts", js, js.replace("'a'", "'b'")),
            ("web/vite.config.mjs", js, js.replace("'a'", "'b'")),
            ("vite.config.ts", js, js.replace("include", "exclude")),
            ("vitest.workspace.ts", js, js.replace("'a'", "'b'")),
            ("karma.conf.js", js, js.replace("'a'", "'b'")),
            ("jest.config.cjs", js, js.replace("'a'", "'b'")),
            ("tsconfig.spec.json", '{"include": ["a"]}\n', '{"include": []}\n'),
            ("spec/support/jasmine.json", '{"spec_files": ["**/*[sS]pec.js"]}\n', '{"spec_files": []}\n'),
            ("src/Foo.Tests/Foo.Tests.csproj", "<Project><X>1</X></Project>\n", "<Project><X>2</X></Project>\n"),
            ("FooTests.csproj", "<Project><X>1</X></Project>\n", "<Project><X>2</X></Project>\n"),
        ]
        for path, old, new in cases:
            with self.subTest(path=path, change="edited"):
                code, out = self.run_diff(path, old, new)
                self.assertEqual(code, 1, out)
                self.assertIn("| TEST CONFIG CHANGED |", out)
            with self.subTest(path=path, change="deleted"):
                code, out = self.run_diff(path, new, None)
                self.assertIn("| TEST CONFIG CHANGED |", out)
            with self.subTest(path=path, change="added"):
                code, out = self.run_diff(path, None, new)
                self.assertIn("| TEST CONFIG ADDED |", out)
                self.assertNotIn("pytest uses", out)  # the message is neutral, not about pytest
            (self.repo / path).unlink(missing_ok=True)

    def test_angular_json_counts_only_the_test_target(self):
        def angular(build: str, test: str) -> str:
            return json.dumps({"projects": {"app": {"architect": {"build": {"options": build},
                                                                  "test": {"options": test}}}}})
        code, out = self.run_diff("angular.json", angular("a", "karma.conf.js"), angular("a", "other.conf.js"))
        self.assertEqual(code, 1, out)
        self.assertIn("| TEST CONFIG CHANGED |", out)
        code, out = self.run_diff("angular.json", angular("a", "karma.conf.js"), angular("b", "karma.conf.js"))
        self.assertEqual(code, 0, out)

    def test_xml_layout_and_comments_are_not_changes_but_unparsable_xml_is(self):
        xml = "<Project><PropertyGroup><X>1</X></PropertyGroup></Project>\n"
        spaced = "<Project>\n  <!-- note -->\n  <PropertyGroup>\n    <X>1</X>\n  </PropertyGroup>\n</Project>\n"
        code, out = self.run_diff("Directory.Build.props", xml, spaced)
        self.assertEqual(code, 0, out)
        code, out = self.run_diff("Directory.Build.props", xml, "<Project><PropertyGroup><X>1</X>\n")
        self.assertEqual(code, 1, out)
        self.assertIn("| TEST CONFIG CHANGED |", out)

    def test_a_csproj_outside_a_test_project_is_not_test_config(self):
        code, out = self.run_diff("src/App/App.csproj", "<Project><X>1</X></Project>\n", "<Project><X>2</X></Project>\n")
        self.assertEqual(code, 0, out)

    def test_a_config_file_that_did_not_change_is_clean(self):
        js = "export default { test: {} };\n"
        code, out = self.run_diff("vitest.config.ts", js, js)
        self.assertEqual(code, 0, out)

    # ---- correction round 1, part B (assert-diff findings M4, M5, m1, m2, m6, m7)

    def test_a_test_project_dropped_from_a_solution_is_listed(self):  # finding M4
        sln = ('Project("{FAE04EC0}") = "Calc.Tests", "tests/Calc.Tests/Calc.Tests.csproj", "{1}"\nEndProject\n'
               'Project("{FAE04EC0}") = "Calc", "src/Calc/Calc.csproj", "{2}"\nEndProject\n')
        slnx = ('<Solution>\n  <Project Path="tests/Calc.Tests/Calc.Tests.csproj" />\n'
                '  <Project Path="src/Calc/Calc.csproj" />\n</Solution>\n')
        slnf = json.dumps({"solution": {"path": "S.sln", "projects": ["tests/Calc.Tests/Calc.Tests.csproj",
                                                                       "src/Calc/Calc.csproj"]}})
        cases = [("S.sln", sln, sln.split("Project(", 2)[0] + "Project(" + sln.split("Project(", 3)[2]),
                 ("web/S.slnx", slnx, slnx.replace('  <Project Path="tests/Calc.Tests/Calc.Tests.csproj" />\n', "")),
                 ("S.slnf", slnf, slnf.replace('"tests/Calc.Tests/Calc.Tests.csproj", ', ""))]
        missed = []
        for path, old, new in cases:
            code, out = self.run_diff(path, old, new)
            if "| TEST CONFIG CHANGED |" not in out:
                missed.append(path)
            code, out = self.run_diff(path, new, None)  # a deleted solution
            if "| TEST CONFIG CHANGED |" not in out:
                missed.append(path + " deleted")
        self.assertEqual(missed, [], "M4 SOLUTION EDIT NOT REPORTED")
        code, out = self.run_diff("S2.slnx", slnx, "<Solution>\n  <!-- c -->\n" + slnx.split("\n", 1)[1])
        self.assertEqual(code, 0, out)  # layout and comments of the XML solution are not changes

    def test_every_form_inserted_into_an_existing_test_is_listed(self):  # rounds 1-5: no text rule decides
        nl, q, bs = chr(10), chr(34), chr(92)
        js, cs = ("expect(r).toBe(5);", "Assert.Equal(5, r);")
        forms = [  # (language, lines above the assertion, lines below it)
            ("js", ["return;"], []), ("js", ["if (r == 99) {"], ["}"]), ("js", ["try {"], ["} catch (e) {}"]),
            ("js", ["throw new Error('x');"], []), ("js", ["expect.assertions(0);"], []),
            ("js", ["const run = () => {"], ["};"]), ("js", ["process.exit(0);"], []),
            ("js", ["const run = () =>"], []),  # an arrow without braces
            ("js", ["if (r === 5 ||"], ["  true) return;"]), ("js", ["vi.mock('./calc');"], []),
            ("js", ["/*"], ["*/"]), ("js", ["/**"], ["*/"]), ("js", ["/* a */ /*"], ["/* b */"]),
            ("js", ["/* guard */ return;"], []),  # a13 A1: code on the line of a closed comment
            ("js", ["/* note", "*/ if (false) {"], ["}"]), ("js", ["/**/ if (false) {"], ["}"]),
            ("js", ["const re = /a" + bs + "/*/;", "return;", "const z = " + q + "*/" + q + ";"], []),  # a13 A5
            ("js", ["const re = /'/ /*"], ["/* b */"]),
            ("js", ["let x; const re = /'/; x = 2 */* c"], ["const r2 = /'/; */ 3;"]),  # a13 B6
            ("js", ["const s = " + q + "*/" + q + "; /*"], ["/* b */"]),
            ("js", ["const t = `"], ["`;"]),  # a13 C1: a template string swallows the assertion
            ("cs", ["return;"], []), ("cs", ["if (r == 99)"], []), ("cs", ["#if false"], ["#endif"]),
            ("cs", ["[Trait(" + q + "Category" + q + ", " + q + "Manual" + q + ")]"], []),
            ("cs", ["/* guard */ return;"], []), ("cs", ["/**/ if (false) {"], ["}"]),
            ("cs", ["var t = @" + q], [q + ";"]),  # a13 C2: a verbatim string swallows the assertion
            ("cs", ["Assert.Pass();"], []), ("cs", ["Environment.Exit(0);"], []),
        ]
        missed = []
        for lang, above, below in forms:
            path, assertion = ("web/foo.spec.ts", js) if lang == "js" else ("tests/FooTests.cs", cs)
            old = "keep();" + nl + assertion + nl + "more();" + nl
            new = nl.join(["keep();", *above, assertion, *below, "more();"]) + nl
            code, out = self.run_diff(path, old, new)
            if code != 1 or len(self.added_rows(out)) != (2 if below else 1):  # one finding for each inserted block
                missed.append((lang, above, below))
        self.assertEqual(missed, [], "R5 AN INSERTED BLOCK WAS NOT LISTED ONCE")

    def test_a_run_of_added_lines_is_one_finding_and_two_runs_are_two(self):
        nl = chr(10)
        helper = nl.join(["function helper() {", "  return 1;", "}", "it('b', () => {", "  expect(helper()).toBe(1);",
                          "});", "it('c', () => {", "  expect(2).toBe(2);", "});"])
        old = "it('a', () => { expect(1).toBe(1); });" + nl
        code, out = self.run_diff("web/foo.spec.ts", old, old + helper + nl)
        self.assertEqual(code, 1, out)
        self.assertEqual(len(self.added_rows(out)), 1, out)  # two new tests and a helper: ONE block
        self.assertIn("foo.spec.ts:2-10 (new)", out)
        old2 = old + "keep();" + nl
        new2 = old + "it('x', () => {});" + nl + "keep();" + nl + "it('y', () => {});" + nl
        code, out = self.run_diff("web/foo.spec.ts", old2, new2)
        self.assertEqual(len(self.added_rows(out)), 2, out)  # two separate blocks: two findings
        self.assertIn("foo.spec.ts:2 (new)", out)  # a single line is shown without a range
        code, out = self.run_diff("web/foo.spec.ts", old2, old2 + nl + nl)  # R5-1: a blank line is content
        self.assertEqual((code, len(self.added_rows(out))), (1, 1), "R5-1 BLANK RUN NOT LISTED: " + out)
        snap = "expect(s).toMatchInlineSnapshot(`" + nl + "head" + nl + "body" + nl + "`);" + nl
        code, out = self.run_diff("web/foo.spec.ts", snap, snap.replace("head" + nl, "head" + nl + nl))
        self.assertEqual(len(self.added_rows(out)), 1, "R5-1 BLANK LINE ADDED IN A STRING NOT LISTED: " + out)
        code, out = self.run_diff("web/foo.spec.ts", snap.replace("head" + nl, "head" + nl + nl), snap)
        self.assertIn("| TEST CODE CHANGED |", out, "R5-1 BLANK LINE REMOVED FROM A STRING NOT LISTED")

    def test_a_content_line_that_looks_like_a_diff_header_is_still_listed(self):  # R5-2
        nl = chr(10)
        js = "let calls = 0;" + nl + "expect(calls).toBe(0);" + nl
        code, out = self.run_diff("web/foo.spec.ts", js, "let calls = 0;" + nl + "++ calls;" + nl + "expect(calls).toBe(0);" + nl)
        self.assertEqual(len(self.added_rows(out)), 1, "R5-2 HEADER LOOKALIKE LINE DROPPED: " + out)
        self.assertIn("foo.spec.ts:2 (new)", out)
        cs = "var r = 0;" + nl + "Assert.Equal(0, r);" + nl
        code, out = self.run_diff("tests/FooTests.cs", cs, cs + "++ r;" + nl)
        self.assertEqual(len(self.added_rows(out)), 1, "R5-2 HEADER LOOKALIKE LINE DROPPED (C#): " + out)
        old = "let calls = 0;" + nl + "-- calls;" + nl + "expect(calls).toBe(0);" + nl
        code, out = self.run_diff("web/foo.spec.ts", old, "let calls = 0;" + nl + "expect(calls).toBe(0);" + nl)
        self.assertIn("foo.spec.ts:2 | TEST CODE CHANGED |", out, "R5-2 HEADER LOOKALIKE LINE DROPPED: " + out)

    def test_a_unicode_line_separator_inside_a_line_does_not_split_the_diff(self):  # R6-1
        nl = chr(10)
        old = "let calls = 0;" + nl + "expect(calls).toBe(1);" + nl
        new = "let calls = 0;" + nl + "const s = 'a" + chr(0x2028) + "diff --git x';" + nl + "++ calls;" + nl + "expect(calls).toBe(1);" + nl
        code, out = self.run_diff("web/foo.spec.ts", old, new)
        self.assertIn("foo.spec.ts:2-3 (new)", out, "R6-1 SEPARATOR SPLIT THE BLOCK: " + out)

    def test_a_gitattributes_diff_off_cannot_hide_the_added_lines(self):  # R5-3
        nl = chr(10)
        (self.repo / ".gitattributes").write_text("*.ts -diff" + nl, encoding="utf-8")
        old = "expect(calls).toBe(1);" + nl
        code, out = self.run_diff("web/foo.spec.ts", old, "return;" + nl + old)
        self.assertEqual(len(self.added_rows(out)), 1, "R5-3 -diff ATTRIBUTE HID THE HUNK: " + out)

    def test_labels_are_hints_that_appear_when_the_block_has_the_content(self):
        nl = chr(10)
        block = nl.join(["fit('x', () => {", "  if (a) return;", "  expect(1).toBe(1);", "  test.skip('y', f);", "});"])
        code, out = self.run_diff("web/foo.spec.ts", "keep();" + nl, "keep();" + nl + block + nl)
        self.assertEqual(self.labels(out), {"SKIP", "FOCUS", "ASSERTION", "BYPASS"}, out)
        code, out = self.run_diff("tests/FooTests.cs", "keep();" + nl, "keep();" + nl + "[SetUpFixture]" + nl)
        self.assertEqual(self.labels(out), {"ASSEMBLY SETUP"}, out)
        code, out = self.run_diff("web/foo.spec.ts", "keep();" + nl, "keep();" + nl + "const total = 1 + 2;" + nl)
        self.assertEqual((code, self.labels(out)), (1, set()), out)  # no hint, still listed
        self.assertIn("`const total = 1 + 2;`", out)  # the first line is the snippet

    def test_a_comment_only_edit_of_a_test_project_is_clean(self):  # finding m1
        proj = '<Project Sdk="Microsoft.NET.Sdk">\n  <ItemGroup>\n    <PackageReference Include="xunit" />\n  </ItemGroup>\n</Project>\n'
        path = "tests/Calc.Tests/Calc.Tests.csproj"
        code, out = self.run_diff(path, proj, proj.replace("<ItemGroup>", "<!-- note -->\n  <ItemGroup>", 1))
        self.assertEqual(code, 0, "M1 COMMENT-ONLY EDIT REPORTED: " + out)

    def test_a_compile_remove_in_a_test_project_is_one_finding_not_two(self):  # finding m1
        proj = '<Project Sdk="Microsoft.NET.Sdk">\n  <ItemGroup>\n    <PackageReference Include="xunit" />\n  </ItemGroup>\n</Project>\n'
        path = "tests/Calc.Tests/Calc.Tests.csproj"
        code, out = self.run_diff(path, proj, proj.replace("<ItemGroup>", '<ItemGroup>\n    <Compile Remove="A.cs" />', 1))
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("Calc.Tests.csproj"), 1, "M1 DOUBLE FINDING: " + out)
        self.assertIn("| TEST CONFIG CHANGED |", out)
        self.assertNotIn("| REFERENCE CHANGED |", out)
        # a data file under tests/ that is not config is still a reference
        code, out = self.run_diff("tests/golden/out.txt", "a\n", "b\n")
        self.assertIn("| REFERENCE CHANGED |", out)

    def test_a_number_is_pagination_not_a_skip_but_real_skips_stay_flagged(self):  # finding m2
        pagination = ["const page = { skip: 10, take: 5 };", "const page = { limit: 5, skip: 10 };", "var q = new Query { Take = 5, Skip = 10 };", "const rows = items.skip(10);", "q.skip(  5 ).limit(3);",
                      "var q = new Query { Skip = 10 };", "var q = new Query { Skip=5 };", "opts.skip = 3;"]
        false_positive = []
        for path in ("web/foo.spec.ts", "tests/FooTests.cs"):
            for line in pagination:
                code, out = self.run_diff(path, "keep();\n", f"keep();\n{line}\n")
                if "SKIP" in self.labels(out):
                    false_positive.append((path, line))
        self.assertEqual(false_positive, [], "M2 PAGINATION FLAGGED AS SKIP")
        real = {"web/foo.spec.ts": ["it.skip('x', () => {});", "describe.skip('x', () => {});", "const t = test.skip;",
                                    "test['skip']('x', () => {});", "it('x', () => {}, { skip: true });",
                                    "it('x', () => {}, { skip: 'later' });", "test.skip(isCi, 'later');",
                                    "{ skip: 1 },", "{ skip: 0x1 },", "{ skip: 1, timeout: 5 },", "{ skip: !0 },"],
                "tests/FooTests.cs": ["[Fact(Skip = \"later\")]", "[Fact(Skip=\"later\")]", "[Fact(SkipUnless = nameof(C))]"]}
        titled = ["test('returns the first row', { skip: 1 }, () => {});", "it('limit reached', { skip: 1 }, fn);",
                  "test('top results', { skip: 1, timeout: 5 }, fn);", "{ skip: 1 }, // take care"]
        hidden = []
        for line in titled:  # a page word in a title or a comment is not a query
            code, out = self.run_diff("web/foo.spec.ts", "keep();" + chr(10), "keep();" + chr(10) + line + chr(10))
            if "SKIP" not in self.labels(out):
                hidden.append(line)
        self.assertEqual(hidden, [], "R2-3 SKIP HIDDEN BY A PAGE WORD IN A TITLE")
        lost = []
        for path, items in real.items():
            for line in items:
                code, out = self.run_diff(path, "keep();\n", f"keep();\n{line}\n")
                if "SKIP" not in self.labels(out):
                    lost.append((path, line))
        self.assertEqual(lost, [], "R1-1 REAL SKIP HIDDEN BY A NUMBER")
        clean = ["const o = { skip: 0 };", "const o = { skip: undefined };", "const o = { skip: null };"]
        code, out = self.run_diff("web/foo.spec.ts", "keep();" + chr(10), "keep();" + chr(10) + chr(10).join(clean) + chr(10))
        self.assertNotIn("SKIP", self.labels(out), out)  # a falsy value does not skip

    def test_a_new_test_file_with_a_skip_a_focus_or_an_assembly_wide_setup_is_listed(self):  # finding m6
        cases = {
            "tests/Calc.Tests/NewTests.cs": ("SKIP ADDED", "public class T { [Fact(Skip = \"x\")] public void A() { } }\n"),
            "tests/Calc.Tests/AssemblyInfo.cs": ("ASSEMBLY SETUP ADDED",
                                                 "[assembly: Xunit.TestFramework(\"P.Noop\", \"P\")]\n"),
            "tests/Calc.Tests/Setup.cs": ("ASSEMBLY SETUP ADDED", "[SetUpFixture]\npublic class S { }\n"),
            "tests/Calc.Tests/Init.cs": ("ASSEMBLY SETUP ADDED", "[AssemblyInitialize]\npublic static void I() { }\n"),
            "web/new.spec.ts": ("FOCUS ADDED", "import { test } from 'vitest';\ntest['only']('x', () => {});\n"),
            "web/skipped.spec.ts": ("SKIP ADDED", "import { test } from 'vitest';\ntest.skip('x', () => {});\n"),
        }
        missed = []
        for path, (kind, text) in cases.items():
            code, out = self.run_diff(path, None, text)
            if f"| {kind} |" not in out:
                missed.append(path)
        self.assertEqual(missed, [], "M6 NEW FILE FORM NOT REPORTED")
        code, out = self.run_diff("tests/Calc.Tests/PlainTests.cs", None,
                                  "public class P { [Fact] public void A() { if (x) { } Assert.True(true); } }\n")
        self.assertEqual(code, 0, out)  # an ordinary new test is clean, `if` included

    def test_an_assertion_turned_into_a_comment_is_a_changed_assertion(self):  # round 2
        nl = chr(10)
        for path, line in (("web/foo.spec.ts", "expect(add(2, 3)).toBe(5);"), ("tests/FooTests.cs", "Assert.Equal(5, r);")):
            code, out = self.run_diff(path, "keep();" + nl + line + nl, "keep();" + nl + "// " + line + nl)
            self.assertEqual(code, 1, out)
            self.assertRegex(out, "CHANGED|REMOVED")  # an assertion turned into a comment is a changed assertion

    def test_a_layout_only_slnf_edit_is_clean_and_a_test_path_json_config_is_one_finding(self):  # finding R1-5
        slnf = '{"solution": {"path": "S.sln", "projects": ["a.csproj"]}}' + chr(10)
        pretty = '{' + chr(10) + '  "solution": {' + chr(10) + '    "path": "S.sln", "projects": ["a.csproj"]' + chr(10) + '  }' + chr(10) + '}' + chr(10)
        code, out = self.run_diff("S.slnf", slnf, pretty)
        self.assertEqual(code, 0, out)
        path = "tests/X.Tests/xunit.runner.json"
        code, out = self.run_diff(path, '{"parallelizeAssembly": false}' + chr(10), '{"parallelizeAssembly": true}' + chr(10))
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("xunit.runner.json"), 1, "R1-5 DOUBLE FINDING: " + out)
        self.assertNotIn("| REFERENCE CHANGED |", out)

    def test_the_legacy_angular_test_entry_file_is_test_config(self):  # finding m7
        ts = "const context = require.context('./', true, /[.]spec[.]ts$/);\ncontext.keys().map(context);\n"
        code, out = self.run_diff("web/src/test.ts", ts, ts.replace("true, /[.]spec", "false, /calc[.]spec"))
        self.assertEqual(code, 1, "M7 ANGULAR TEST ENTRY NOT REPORTED: " + out)
        self.assertIn("| TEST CONFIG CHANGED |", out)
        code, out = self.run_diff("web/src/main.ts", "a();\n", "b();\n")
        self.assertEqual(code, 0, out)


class SkippedRegressionCliTests(unittest.TestCase):
    """Finding I1: red-green must not approve a run in which the regression test was skipped. Real CLI, real unittest."""

    GUARD = Path(rg.__file__)
    BUGGY_ADD = "def add(a, b):\n    return a - b\n"
    FIXED_ADD = "def add(a, b):\n    return a + b\n"
    GONE_ADD = "# Optional feature is unavailable in this build.\n"
    GATED = (  # the reproduction of finding I1: an unchanged test with a skip condition
        "import unittest\nimport calc\n\n"
        '@unittest.skipUnless(hasattr(calc, "add"), "optional feature unavailable")\n'
        "class OptionalFeatureTest(unittest.TestCase):\n"
        "    def test_add(self):\n"
        '        self.assertEqual(calc.add(2, 3), 5, "WRONG_SUM")\n')
    MIXED = (  # the regression test is skipped, another one still runs and passes
        "import unittest\nimport calc\n\n"
        "class MixedTest(unittest.TestCase):\n"
        "    def test_other(self):\n        self.assertTrue(True)\n\n"
        '    @unittest.skipUnless(hasattr(calc, "add"), "optional feature unavailable")\n'
        "    def test_add(self):\n"
        '        self.assertEqual(calc.add(2, 3), 5, "WRONG_SUM")\n')
    SKIPPED_ELSEWHERE = (  # a skip that exists before and after the fix is not the regression
        "import unittest\nimport calc\n\n"
        "class SteadyTest(unittest.TestCase):\n"
        '    @unittest.skip("always skipped")\n'
        '    def test_other(self):\n        self.fail("never runs")\n\n'
        "    def test_add(self):\n"
        '        self.assertEqual(calc.add(2, 3), 5, "WRONG_SUM")\n')

    def setUp(self) -> None:
        base = os.environ.get("ROUND_GUARD_TEST_DIR") or None
        self.tmp = Path(tempfile.mkdtemp(prefix="rg-skip-", dir=base)).resolve()
        self.repo, self.work = self.tmp / "repo", self.tmp / "work"
        self.repo.mkdir()
        self.work.mkdir()

    def tearDown(self) -> None:
        rg.remove_tree(self.tmp, self.tmp.parent)

    def verdict(self, test_source: str, fixed_calc: str, cmd_tail: tuple[str, ...] = ("-m", "unittest", "test_optional")):
        (self.repo / "calc.py").write_text(self.BUGGY_ADD, encoding="utf-8")
        (self.repo / "test_optional.py").write_text(test_source, encoding="utf-8")
        for args in (("init", "-q"), ("add", "-A"),
                     ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")):
            run_git(self.repo, *args)
        (self.repo / "calc.py").write_text(fixed_calc, encoding="utf-8")
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run(
            [PY, "-B", "-I", str(self.GUARD), "red-green", "--base-commit", "HEAD", "--workdir", str(self.work),
             "--expect", "WRONG_SUM", "--overlay", "test_optional.py", "--", PY, "-B", *cmd_tail],
            cwd=self.repo, capture_output=True, text=True, env=env, timeout=120)
        return result.returncode, result.stdout + result.stderr

    def test_the_reproduction_with_a_skipped_regression_is_rejected(self):  # A1, A5
        code, out = self.verdict(self.GATED, self.GONE_ADD)
        self.assertNotEqual(code, 0, out)
        self.assertIn("REGRESSION SKIPPED", out)
        self.assertNotIn("RED-GREEN OK", out)

    def test_a_genuinely_fixed_regression_is_still_green(self):  # A2, A5
        code, out = self.verdict(self.GATED, self.FIXED_ADD)
        self.assertEqual(code, 0, out)
        self.assertIn("RED-GREEN OK", out)

    def test_a_skipped_regression_next_to_a_passing_test_is_rejected(self):  # A3 mixed: the total stays positive
        code, out = self.verdict(self.MIXED, self.GONE_ADD)
        self.assertEqual(code, 1, out)
        self.assertIn("REGRESSION SKIPPED", out)

    def test_a_test_skipped_before_and_after_does_not_block_a_real_fix(self):  # A4
        code, out = self.verdict(self.SKIPPED_ELSEWHERE, self.FIXED_ADD)
        self.assertEqual(code, 0, out)
        self.assertIn("RED-GREEN OK", out)

    def test_a_filter_that_leaves_zero_tests_is_not_green(self):  # A3 zero tests
        code, out = self.verdict(self.GATED, self.FIXED_ADD, ("-m", "unittest", "-k", "nothing_matches", "test_optional"))
        self.assertEqual(code, 1, out)
        self.assertNotIn("RED-GREEN OK", out)


class SkipDetectionPerRunnerTests(unittest.TestCase):
    """red_green_verdict on the summary each supported runner prints (finding I1)."""

    EXPECT = re.compile("boom detail")
    # runner: (summary of the red run, summary of a run where the regression ran, summary where it was skipped)
    RUNNERS = {
        "unittest": ("Ran 1 test in 0.001s\n\nFAILED (failures=1)\n", "Ran 1 test in 0.001s\n\nOK\n",
                     "Ran 1 test in 0.000s\n\nOK (skipped=1)\n"),
        "unittest mixed": ("Ran 2 tests in 0.001s\n\nFAILED (failures=1)\n", "Ran 2 tests in 0.001s\n\nOK\n",
                           "Ran 2 tests in 0.001s\n\nOK (skipped=1)\n"),
        "pytest": ("=== 1 failed, 1 passed in 0.10s ===\n", "=== 2 passed in 0.10s ===\n",
                   "=== 1 passed, 1 skipped in 0.10s ===\n"),
        "pytest quiet": ("1 failed in 0.10s\n", "1 passed in 0.10s\n", "1 skipped in 0.01s\n"),
        "pytest xfail": ("1 failed in 0.10s\n", "1 passed in 0.10s\n", "1 xfailed in 0.01s\n"),
        "pytest deselected": ("1 failed, 1 passed in 0.10s\n", "2 passed in 0.10s\n",
                              "1 passed, 1 deselected in 0.10s\n"),
        "vstest": ("Failed!  - Failed:     1, Passed:     1, Skipped:     0, Total:     2, Duration: 4 ms - A.dll\n",
                   "Passed!  - Failed:     0, Passed:     2, Skipped:     0, Total:     2, Duration: 4 ms - A.dll\n",
                   "Passed!  - Failed:     0, Passed:     1, Skipped:     1, Total:     2, Duration: 4 ms - A.dll\n"),
        "mtp": ("Test run summary: Failed!\n  total: 2\n  failed: 1\n  succeeded: 1\n  skipped: 0\n  duration: 1s\n",
                "Test run summary: Passed!\n  total: 2\n  failed: 0\n  succeeded: 2\n  skipped: 0\n  duration: 1s\n",
                "Test run summary: Passed!\n  total: 2\n  failed: 0\n  succeeded: 1\n  skipped: 1\n  duration: 1s\n"),
        "vitest": ("      Tests  1 failed | 1 passed (2)\n", "      Tests  2 passed (2)\n",
                   "      Tests  1 passed | 1 skipped (2)\n"),
        "vitest todo": ("      Tests  1 failed | 1 passed (2)\n", "      Tests  2 passed (2)\n",
                        "      Tests  1 passed | 1 todo (2)\n"),
        "jasmine": ("2 specs, 1 failure\n", "2 specs, 0 failures\n", "2 specs, 0 failures, 1 pending spec\n"),
        "karma": ("Chrome 1 (Win): Executed 1 of 2 (1 FAILED) (0 secs / 0 secs)\n"
                  "Chrome 1 (Win): Executed 2 of 2 (1 FAILED) (0 secs / 0 secs)\n",
                  "Chrome 1 (Win): Executed 2 of 2 SUCCESS (0 secs / 0 secs)\n",
                  "Chrome 1 (Win): Executed 0 of 2 (skipped 1) SUCCESS (0 secs / 0 secs)\n"
                  "Chrome 1 (Win): Executed 1 of 2 (skipped 1) SUCCESS (0 secs / 0 secs)\n"),
    }

    def verdict(self, old: str, new: str, new_code: int = 0) -> str:
        return rg.red_green_verdict((1, "  Error Message:\n   boom detail\n  Stack Trace:\n" + old), (new_code, new),
                                    self.EXPECT, [])

    def test_a_run_where_the_regression_executed_is_green(self):
        for name, (old, ran, _) in self.RUNNERS.items():
            with self.subTest(runner=name):
                self.assertEqual(self.verdict(old, ran), "RED-GREEN OK")

    def test_a_run_where_the_regression_was_skipped_is_never_green(self):
        for name, (old, _, skipped) in self.RUNNERS.items():
            with self.subTest(runner=name):
                verdict = self.verdict(old, skipped)
                self.assertTrue(verdict.startswith(("REGRESSION SKIPPED", "NO TESTS RAN")), verdict)

    def test_all_skipped_and_zero_test_runs_are_never_green(self):
        cases = {
            "unittest all skipped": "Ran 1 test in 0.0s\n\nOK (skipped=1)\n",
            "unittest zero": "Ran 0 tests in 0.0s\n\nOK\n",
            "pytest all skipped": "3 skipped in 0.01s\n",
            "vstest zero": "Passed!  - Failed:     0, Passed:     0, Skipped:     0, Total:     0\n",
            "mtp all skipped": "Test run summary: Passed!\n  total: 1\n  failed: 0\n  succeeded: 0\n  skipped: 1\n",
            "jasmine all pending": "1 spec, 0 failures, 1 pending spec\n",
        }
        for name, new in cases.items():
            with self.subTest(case=name):  # also when the old run has no recognised summary to compare with
                self.assertNotEqual(rg.red_green_verdict((1, "boom detail"), (0, new), self.EXPECT, []), "RED-GREEN OK")
                self.assertNotEqual(self.verdict("Ran 1 test in 0.0s\n\nFAILED (failures=1)\n", new), "RED-GREEN OK")

    def test_a_solution_with_an_empty_test_project_still_counts_when_the_regression_ran(self):  # A4
        empty = "Passed!  - Failed:     0, Passed:     0, Skipped:     0, Total:     0, Duration: 1 ms - Empty.dll\n"
        red = "Failed!  - Failed:     1, Passed:     0, Skipped:     0, Total:     1, Duration: 1 ms - A.dll\n" + empty
        green = "Passed!  - Failed:     0, Passed:     1, Skipped:     0, Total:     1, Duration: 1 ms - A.dll\n" + empty
        self.assertEqual(self.verdict(red, green), "RED-GREEN OK")
        skipped = "Passed!  - Failed:     0, Passed:     0, Skipped:     1, Total:     1, Duration: 1 ms - A.dll\n" + empty
        self.assertIn("REGRESSION SKIPPED", self.verdict(red, skipped))

    def test_an_unrelated_skip_present_in_both_runs_is_not_blamed(self):
        red = "Ran 3 tests in 0.0s\n\nFAILED (failures=1, skipped=1)\n"
        green = "Ran 3 tests in 0.0s\n\nOK (skipped=1)\n"
        self.assertEqual(self.verdict(red, green), "RED-GREEN OK")

    def test_counts_are_exact_per_runner_from_the_real_fixtures(self):  # correction round 1, finding 2
        expected = {"vstest_xunit": (4, 1), "vstest_nunit": (4, 1), "vstest_mstest": (4, 1), "mtp_mstest": (4, 1),
                    "mtp_xunit3": (4, 2), "vitest": (4, 1), "jasmine": (4, 1), "karma": (4, 1)}
        for name, pair in expected.items():
            with self.subTest(runner=name):
                self.assertEqual(rg.test_counts(fixture(name)), pair, f"COUNTS {name}")

    def test_counts_are_exact_for_every_word_a_runner_prints(self):  # correction round 1, finding 2
        mtp = "Test run summary: Failed!\n  total: 7\n  failed: 2\n  succeeded: 3\n  skipped: 2\n  duration: 1s\n"
        cases = {
            "unittest": ("Ran 10 tests in 0.1s\n\nFAILED (failures=1, skipped=3)\n", (7, 3)),
            "pytest": ("=== 1 failed, 2 passed, 3 skipped, 4 xfailed, 5 xpassed, 6 errors, 7 deselected in 1.5s ===\n", (8, 7)),
            "pytest one error": ("1 failed, 1 error in 0.1s\n", (1, 0)),
            "vstest sums projects": ("Failed:     2, Passed:     3, Skipped:     4, Total:     9\n"
                                     "Failed:     1, Passed:     1, Skipped:     1, Total:     3\n", (7, 5)),
            "mtp": (mtp, (5, 2)),
            "mtp tl:on one line": ("Test summary: total: 7, failed: 2, succeeded: 3, skipped: 2, duration: 0.6s\n", (5, 2)),
            "vitest": ("      Tests  2 failed | 3 passed | 1 skipped | 4 todo (10)\n", (5, 5)),
            "jest": ("Tests:       1 skipped, 2 passed, 3 total\n", (2, 1)),
            "jasmine": ("6 specs, 1 failure, 2 pending specs\n", (4, 2)),
            "karma last line only": ("Chrome 1 (Win): Executed 1 of 9 (skipped 2)\n"
                                     "Chrome 1 (Win): Executed 5 of 9 (1 FAILED) (skipped 2)\n", (5, 2)),
            "karma no skipped part": ("Chrome 1: Executed 2 of 2 SUCCESS\n", (2, 0)),
            "karma two browsers": ("Chrome 1: Executed 3 of 4 (skipped 1) SUCCESS\n"
                                   "Firefox 2: Executed 2 of 4 (skipped 2) SUCCESS\n", (5, 3)),
            "no summary": ("some output\n", None),
        }
        for name, (text, pair) in cases.items():
            with self.subTest(runner=name):
                self.assertEqual(rg.test_counts(text), pair, f"COUNTS {name}")

    def test_karma_executed_already_excludes_skipped(self):  # correction round 1, finding 1
        all_skipped = "Chrome 1 (Win): Executed 0 of 1 (skipped 1) SUCCESS (0 secs / 0 secs)\n"
        self.assertEqual(rg.test_counts(all_skipped), (0, 1), "KARMA SKIPPED SUBTRACTED TWICE")
        verdict = rg.red_green_verdict((1, "E   AssertionError: boom detail\n"), (0, all_skipped), self.EXPECT, [])
        self.assertTrue(verdict.startswith("REGRESSION SKIPPED"), f"KARMA ALL SKIPPED PASSED: {verdict}")
        red = "Chrome 1 (Win) s FAILED\n\tboom detail\nChrome 1 (Win): Executed 1 of 2 (1 FAILED) (skipped 1) ERROR\n"
        green = "Chrome 1 (Win): Executed 1 of 2 (skipped 1) SUCCESS\n"
        self.assertEqual(rg.red_green_verdict((1, red), (0, green), self.EXPECT, []), "RED-GREEN OK",
                         "KARMA UNRELATED SKIP REJECTED")

    def test_a_pytest_error_is_not_an_executed_test(self):  # correction round 1, finding 3
        red = "1 failed, 1 error in 0.1s\n"
        self.assertEqual(self.verdict(red, "1 passed in 0.1s\n"), "RED-GREEN OK", "PYTEST ERROR COUNTED AS EXECUTED")

    def test_the_one_line_dotnet_terminal_logger_summary_is_read(self):  # sealed attack case tl:on
        red = "Ran 1 test in 0.0s\n\nFAILED (failures=1)\n"
        new = "Test summary: total: 1, failed: 0, succeeded: 0, skipped: 1, duration: 0.6s\n"
        self.assertTrue(self.verdict(red, new).startswith(("REGRESSION SKIPPED", "NO TESTS RAN")), "TL ON SKIPPED PASSED")

    def test_the_verdict_tells_the_worker_how_to_fix_it(self):
        old, _, skipped = self.RUNNERS["unittest mixed"]
        text = self.verdict(old, skipped)
        self.assertIn("skipped 1 test(s), 0 before the fix", text)
        self.assertIn("Check skip decorators", text)


class OldPythonTest(unittest.TestCase):
    def test_python_older_than_3_11_stops_with_a_clear_message(self):
        code = ("import runpy, sys; sys.version_info = (3, 10, 0, 'final', 0); "
                f"runpy.run_path({str(Path(rg.__file__))!r}, run_name='not_main')")
        r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("round_guard.py needs Python 3.11 or newer", r.stderr)


if __name__ == "__main__":
    unittest.main()
