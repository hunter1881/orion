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
        self.assertIn("| SKIP ADDED |", out)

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


if __name__ == "__main__":
    unittest.main()
