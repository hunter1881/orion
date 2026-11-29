"""Guards for a fix round between a worker and an independent reviewer.

Subcommands:
  snapshot NAME      Save the current working tree (tracked changes and untracked, non-ignored files) as
                     refs/rounds/NAME. Never touches the working tree, the real index or any branch.
  red-green          Prove that a regression test fails on the snapshot taken before the fix, for a specific
                     expected reason, and passes on the current tree.
  seal DIR           Record the sha256 of every file in the reviewer's attack folder.
  verify DIR         Detect changed, missing or new files against the seal and the digest handed over.
  assert-diff        List weakened, removed, skipped or deselected tests since a snapshot.

Exit codes: 0 = guard passed, 1 = guard failed, 2 = not verifiable or bad usage.
Standard library only; run with `python -I`.
"""

from __future__ import annotations

import argparse
import ast
import collections
import configparser
import datetime as dt
import fnmatch
import functools
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
if sys.version_info < (3, 11):  # tomllib is in the standard library from 3.11
    sys.exit("round_guard.py needs Python 3.11 or newer (it reads TOML with tomllib); found "
             f"{sys.version_info[0]}.{sys.version_info[1]}. Install Python 3.11+ and run it with that one.")

import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath

REF_PREFIX = "refs/rounds/"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SEAL_FILE = "SEAL.json"
TAIL_LINES = 40
SNAPSHOT_IDENTITY = {
    "GIT_AUTHOR_NAME": "round-guard",
    "GIT_AUTHOR_EMAIL": "round-guard@localhost",
    "GIT_COMMITTER_NAME": "round-guard",
    "GIT_COMMITTER_EMAIL": "round-guard@localhost",
}
GIT_SAFE = ["-c", "core.quotePath=false", "-c", "core.symlinks=false"]

# An --expect that matches any of these typical failure lines says nothing about THIS defect.
FAILURE_SAMPLES = (
    "AssertionError", "AssertionError: assert 1 == 2", "E       assert 1 == 2", "E   assert 1 == 2",
    "E       NameError: name 'x' is not defined", "E   ValueError: y", "x.py:7: NameError",
    "FAILED tests/test_x.py::test_x - ValueError: y", "Traceback (most recent call last):",
    'File "x.py", line 3, in test_x', "1 failed, 2 passed in 0.12s", "ERROR: test_x (tests.test_x.T.test_x)",
    "FAIL: test_x (tests.test_x.T.test_x)", "FAILED (failures=1)", "Ran 1 test in 0.001s", "Error", "Exception",
    "error", "failed", "Failed", "ERROR", "FAIL", "assert", "KeyError: 'x'", "TypeError: bad operand",
    "short test summary info", "Captured stdout call", "FAILURES", "=== 1 failed in 0.12s ===",
    "error CS0117: 'Calc' does not contain a definition for 'Add'", "error CS1002: ; expected",
    "error TS2339: Property 'x' does not exist on type 'Y'", "error TS2304: Cannot find name 'x'",
    "Assert.Equal() Failure: Values differ", "Assert.AreEqual failed.", "Assert.IsTrue failed.",
    "Test method X.Y threw exception:", "Failed!  - Failed: 3, Passed: 1, Skipped: 1, Total: 5",
    "Test run summary: Failed!", "Executed 1 of 5 (1 FAILED)", "TOTAL: 3 FAILED, 1 SUCCESS", "1 specs, 1 failure",
    # labels that every equality or boolean failure of the dotnet and JS runners prints (the VALUES stay specific)
    "Expected: True", "Actual:   False", "Expected: False", "Actual:   True", "But was:  False", "But was:  True",
    "Assert.True() Failure", "Assert.False() Failure", "Assert.True Failure", "Assert.False Failure", "Assert.NotNull() Failure", "Assert.Null() Failure",
    "Xunit.Sdk.XunitException", "Xunit.MicrosoftTestingPlatform.XunitException: Assert.True() Failure",
    "expected false to be true // Object.is equality", "expected true to be false // Object.is equality",
    "- Expected", "+ Received", "Expected false to be true.", "Expected true to be false.",
    "The name 'x' does not exist in the current context",
    "The type or namespace name 'X' could not be found (are you missing a using directive or an assembly reference?)",
    "Module '\"x\"' has no exported member 'y'.",
)
# A compile error is identified by its code plus the member it names: a pattern that matches only the code is generic.
# Allow-list: only the lines where a runner REPORTS a failure can carry the reason (Python runners).
FAILURE_LINE_RES = (
    re.compile(r"^E\s+(.+)$"),                    # pytest detail lines
    re.compile(r"^FAILED \S+ - (.+)$"),           # pytest short summary, after the test id
    re.compile(r"^((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?:Error|Exception|Failure|Exit)\b.*)$"),  # exception lines
)
# Compile errors (dotnet `error CS0117: ...`, tsc `error TS2339: ...`): the location prefix and the trailing
# `[project.csproj]` are dropped, the diagnostic itself is the reason.
COMPILE_ERROR_RE = re.compile(
    r"^(?:.*?\(\d+(?:,\d+)?\)\s*:\s*|.*?:\d+:\d+\s+-\s+|)(error (?:CS|TS)\d+:.+?)"
    r"(?:\s+\[[^\]]*\.(?:csproj|vbproj|fsproj|sln|slnx)\])?\s*$"
)
# Runners that print the detail indented or after a header: (start, stop, skip). The reason is the text BETWEEN
# a start line and the first stop line (so stack traces, captured stdout and code frames are never included).
# VSTest (`dotnet test`: xUnit, NUnit, MSTest), Microsoft.Testing.Platform, Vitest, Jasmine, Karma.
_VSTEST_HEADER = r"^  (?:Failed|Skipped|Passed) \S.* \[(?:< ?)?[\d.,]+ ?m?s\]$"
FAILURE_BLOCKS = (
    (re.compile(r"^\s+Error Message:\s*$"),
     re.compile(r"^\s+(?:Stack Trace:|Standard (?:Output|Error) Messages:)\s*$|" + _VSTEST_HEADER), None),
    (re.compile(r"^failed \S.*\((?:< ?)?\d[\d.,]*\s?m?s\)$"),
     re.compile(r"^ {4}at |^(?:failed|skipped|passed) \S|\) failed with \d+ error|^Exit code:"
                r"|^\s+(?:Standard output|Error output)\s*$"),
     re.compile(r"^\s+from .+\(net[\w.]+\|\w+\)\s*$")),
    (re.compile(r"^ FAIL  \S.* > .*$"), re.compile(r"^ ❯ |^⎯"), None),
    (re.compile(r"^\s+Message:\s*$"), re.compile(r"^\s+Stack:\s*$|^\d+\) |^Pending:|^\d+ specs?, "), None),
    (re.compile(r"^.+ FAILED$"), re.compile(r"^\t\s*at |^\S"), None),
)
MAX_BLOCK_LINES = 60  # a block that never stops (unknown format) must not swallow the rest of the output
# NUnit echoes the assertion expression above `Expected:`; it is source, never the reason.
ECHOED_ASSERT_RE = re.compile(r"^Assert\.That\(.*\)$")
# MSTest wraps an exception as "Test method <Namespace.Class.Method> threw exception:" (the test's own name) and
# appends the source text of the arguments to a failed assert: `'expected' expression: 'Calc.Add(2, 3)'`.
TEST_IDENTITY_LINE_RE = re.compile(r"^Test method \S+ threw exception:$")
# The expression may contain quotes and spaces: it ends at a quote followed by `, 'name' expression:`, by `.` and a space, or by the end.
ECHOED_EXPRESSION_RE = re.compile(r"\s*'\w+' expression: '.*?'(?=,\s*'\w+' expression: |\.\s|[.,]?\s*$)[.,]?")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")  # colour and cursor codes (FORCE_COLOR=1)
# A run that executed nothing proves nothing, whatever its exit code.
NO_TESTS_RE = re.compile(
    r"^\s*(?:warning:\s*)?(?:No test matches the given testcase filter|No test is available|No test files found"
    r"|No affected test files found|No specs found|Zero tests ran"
    r"|Tests\s+no tests\b|Tests\s+(?:\d+ (?:skipped|todo)(?: \| )?)+\s*\(\d+\)\s*$)",  # Vitest -t matching nothing
    re.IGNORECASE | re.MULTILINE)
# A runner summary that shows at least one test executed. A solution with several test projects prints the
# "no test" message for one project while another ran: that run did execute tests.
TESTS_RAN_RE = re.compile(
    r"\bTotal:\s*[1-9]\d*\b"                              # VSTest: Passed!  - Failed: 0, Passed: 1, ..., Total: 1
    r"|^\s*total:\s*[1-9]\d*\s*$"                         # Microsoft.Testing.Platform summary
    r"|^\s*Tests\s+.*\b[1-9]\d* (?:passed|failed)"        # Vitest
    r"|\b[1-9]\d* specs?, \d+ failures?"                  # Jasmine
    r"|\bExecuted [1-9]\d* of \d+", re.MULTILINE)         # Karma
# Executed and skipped test counts that a runner summary prints. A positive total proves nothing about the
# regression test (a skip decorator turns it into "skipped" while other tests still run), so the verdict compares the
# counts of the run before the fix with the counts of the run after it.
_COUNT_PAIR_RE = re.compile(r"(\d+) (failed|passed|skipped|todo|errors?|xfailed|xpassed|deselected)\b")
_UNITTEST_RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
_UNITTEST_SKIPPED_RE = re.compile(r"^(?:OK|FAILED) \(.*\bskipped=(\d+)", re.MULTILINE)
_PYTEST_SUMMARY_RE = re.compile(r"^[\s=]*(?:\d+ \w+(?:, )?)+ in \d[\d.]*s\b.*$", re.MULTILINE)
_VSTEST_COUNTS_RE = re.compile(r"\bFailed:\s*(\d+), Passed:\s*(\d+), Skipped:\s*(\d+), Total:\s*\d+")
_MTP_LINE_RE = re.compile(r"^Test summary: total: \d+, failed: (\d+), succeeded: (\d+), skipped: (\d+)", re.MULTILINE)  # dotnet --tl:on
_MTP_BLOCK_RE = re.compile(r"^Test run summary:.*\n((?:[ \t]+\w+: .*\n?)+)", re.MULTILINE)
_VITEST_JEST_RE = re.compile(r"^\s*Tests:?\s+(?!no tests)(.+?)(?:\s*\(\d+\)|, \d+ total)\s*$", re.MULTILINE)
_JASMINE_RE = re.compile(r"^(\d+) specs?, \d+ failures?(?:, (\d+) pending specs?)?", re.MULTILINE)
_KARMA_RE = re.compile(r"^(.*?)\bExecuted (\d+) of \d+(?: \(\d+ FAILED\))?(?: \(skipped (\d+)\))?", re.MULTILINE)


def test_counts(text: str) -> tuple[int, int] | None:
    """(executed, skipped) summed over every runner summary in the output, or None when none is recognised.

    Executed means passed or failed; skipped also covers todo, pending and xfail (the test body proved nothing).
    """
    found = False
    executed = skipped = 0
    for match in _UNITTEST_RAN_RE.finditer(text):
        found, executed = True, executed + int(match.group(1))
    for match in _UNITTEST_SKIPPED_RE.finditer(text):
        executed, skipped = executed - int(match.group(1)), skipped + int(match.group(1))
    for line in _PYTEST_SUMMARY_RE.findall(text):
        for number, word in _COUNT_PAIR_RE.findall(line):
            found = True
            if word in ("failed", "passed", "xpassed"):  # an error is a setup or teardown problem, not a run
                executed += int(number)
            elif word in ("skipped", "xfailed"):
                skipped += int(number)
    for failed, passed, skip in _VSTEST_COUNTS_RE.findall(text):
        found, executed, skipped = True, executed + int(failed) + int(passed), skipped + int(skip)
    for block in _MTP_BLOCK_RE.findall(text):
        values = {key: int(number) for key, number in re.findall(r"(\w+): (\d+)", block)}
        found = True
        executed += values.get("failed", 0) + values.get("succeeded", 0)
        skipped += values.get("skipped", 0)
    for failed, passed, skip in _MTP_LINE_RE.findall(text):
        found, executed, skipped = True, executed + int(failed) + int(passed), skipped + int(skip)
    for body in _VITEST_JEST_RE.findall(text):
        for number, word in _COUNT_PAIR_RE.findall(body):
            found = True
            if word in ("failed", "passed"):
                executed += int(number)
            elif word in ("skipped", "todo"):
                skipped += int(number)
    for specs, pending in _JASMINE_RE.findall(text):
        found, executed, skipped = True, executed + int(specs) - int(pending or 0), skipped + int(pending or 0)
    karma_last: dict[str, tuple[int, int]] = {}  # the progress line is reprinted; the last one per browser counts
    for prefix, ran, skip in _KARMA_RE.findall(text):
        karma_last[prefix] = (int(ran), int(skip or 0))  # Karma's "Executed X" is success + failed: it excludes skipped
    for ran, skip in karma_last.values():
        found, executed, skipped = True, executed + ran, skipped + skip
    return (executed, skipped) if found else None


def skipped_regression(old_out: str, new_out: str) -> str | None:
    """Why the run after the fix cannot prove the regression test ran, or None when nothing points that way."""
    new = test_counts(new_out)
    if new is None:
        return None
    old = test_counts(old_out)
    if new[0] <= 0:
        return f"the run on the current code executed no test ({new[1]} skipped)"
    if old is None:
        return None
    if new[1] > old[1]:
        return (f"the run on the current code skipped {new[1]} test(s), {old[1]} before the fix "
                f"(executed {new[0]}, {old[0]} before the fix)")
    if new[0] < old[0]:
        return f"the run on the current code executed {new[0]} test(s), {old[0]} before the fix ({new[1]} skipped)"
    return None


# Test, method, class and suite names: they appear in runner headers and in some messages ("Test method X threw").
# Two groups: (1) Python `def test_x` and C# test methods, (2) the string of JS `it/test/describe(...)`.
TEST_NAME_RE = re.compile(
    r"\b(?:def\s+(?=test)|(?:void|Task)\s+)([A-Za-z_]\w*)\s*\("
    r"|\b(?:it|test|describe|context|suite)\s*\(\s*['\"`]([^'\"`]+)")

CODE_SUFFIXES = {".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".cs"}
TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs)/|(^|/)test_[^/]*\.py$|_test\.py$|\.(test|spec)\.[cm]?[jt]sx?$"
    r"|Specs?\.[cm]?[jt]sx?$"  # Jasmine: fooSpec.js
    r"|Tests?\d*\.cs$"  # FooTest.cs, FooTests.cs, UnitTest1.cs
    r"|(^|/)[^/]*Tests?/"  # Foo.Tests/, Foo.UnitTests/, Foo.IntegrationTests/, FooTests/
    r"|(^|/)conftest\.py$"
)
# Config files that decide which tests run, as git glob patterns matched in any folder. Python's conftest.py is
# code and is compared with `ast` instead. Files whose test part cannot be isolated (vite.config.*, karma, jest)
# count as changed on any edit.
TEST_CONFIG_FILES = (
    "pyproject.toml", "pytest.toml", ".pytest.toml", "pytest.ini", "setup.cfg", "tox.ini",
    "package.json", "jest.config.*", "vitest.config.*", "vite.config.*", "vitest.workspace.*",
    "karma.conf.*", "angular.json", "tsconfig.spec.json", "jasmine.json",
    "Directory.Build.props", "Directory.Build.targets", "Directory.Packages.props",
    "*.runsettings", ".runsettings", "testconfig.json", "xunit.runner.json", "global.json",
    "*.sln", "*.slnx", "*.slnf",  # dropping a test project from a solution stops its tests
    "src/test.ts",  # legacy Angular: require.context decides which specs load
)
XML_CONFIG_SUFFIXES = (".runsettings", ".props", ".targets", ".csproj", ".slnx")
WHOLE_JSON_CONFIGS = ("tsconfig.spec.json", "jasmine.json", "testconfig.json", "xunit.runner.json", "global.json")
# Regex fallback for languages without a parser in the standard library (JS/TS, C#).
ASSERT_RE = re.compile(
    r"\bassert\b|\bassert\w*\s*\(|self\.assert\w+\s*\(|pytest\.(raises|approx|warns)\b|\bexpect\s*\("
    r"|\b\w*Assert\.\w+|\.Should\w*|\.should\b|\bShould\.\w+|\bverify\s*\(|\.Verify\w*\s*\("
    r"|\.(?:DidNotReceive|Received)\w*\s*\(|\bexpectAsync\s*\(|\bexpect\.(?:assertions|hasAssertions)\b"
)
# A focus silently skips every OTHER test, so it is reported on its own. `fit(` must not be the tail of a name
# (`benefit(`, `profit(`) nor a method (`model.fit(`); `.only` is flagged wherever it appears.
FOCUS_RE = re.compile(r"(?<![\w.])(?:fit|fdescribe|ftest)\s*\(|\.only\b|\bonly\s*:\s*true\b|\[\s*['\"]only['\"]\s*\]")
SKIP_RE = re.compile(
    r"pytest\.mark\.(?:skip|skipif|xfail)\b|pytest\.(?:skip|xfail|importorskip)\s*\(|@unittest\.skip"
    r"|\bskipTest\s*\(|SkipTest\b|\.(?:skip|todo|fails)\s*\((?!\s*\d)|\.(?:skip|todo|fails)\.\w+|\.(?:skipIf|runIf)\b"
    # `const t = test.skip;` (an alias), `test['skip'](...)`. A NUMBER is pagination, never a skip:
    # `.skip(10)` here; `{ skip: 10, take: 5 }` and C# `Skip = 10` outside an attribute in `strip_pagination`.
    # Any other value of `skip:` (`1`, `0x1`, `!0`, a string) is a real skip: Vitest skips on any truthy value.
    r"|\.skip\s*(?:[;,)]|$)|\[\s*['\"](?:skip|todo|fails)['\"]\s*\]"
    r"|\bx(?:it|describe|test|specify)\s*\(|\[Ignore\b|\bSkip(?:Unless|When)?\s*="
    r"|\bskip\s*:\s*(?!(?:false|0|undefined|null)\b)\S"
    # Jasmine pending(): a bare call, or a method of any object (flagged on purpose, conservative).
    r"|\bpending\s*\("
    r"|\bAssert\.(?:Skip\w*|Ignore\w*|Inconclusive)\b|\bSkip\.(?:If|IfNot)\s*\(|\bAssume\.\w+"
    r"|\[(?:Explicit|Platform|OSCondition|CICondition)\b"
)
# Words that can switch an assertion off without touching its text (an early exit, a condition, a loop, a try, a
# deferred block, a stop of the whole run, `expect.assertions(0)`, a category attribute). Used ONLY as a label on
# a "TEST LINES ADDED" finding: it never decides whether lines are listed.
BYPASS_RE = re.compile(
    r"(?:^|[;{})])\s*(?:return|throw|goto|if|else|while|for|foreach|switch|try|catch|finally|do)\b"
    r"|^\s*(?:#\s*(?:if|elif|else)\b|(?:async\s+)?function\b|(?:void|Task)\s+\w+\s*\()"  # directive, local function
    r"|^\s*(?:const|let|var|Action\S*|Func\S*)\b[^=]*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*=>\s*\{\s*$"  # deferred block
    r"|\bexpect\.assertions\(\s*0\s*\)|\bAssert\.Pass\b|\b(?:process\.exit|Environment\.(?:Exit|FailFast))\s*\("
    r"|\[\s*(?:Trait|Category|TestCategory)\b", re.M)
# What a NEW test file can do to other tests besides focusing: an assembly or namespace wide setup.
ASSEMBLY_SETUP_RE = re.compile(r"\[\s*(?:assembly\s*:|SetUpFixture\b|AssemblyInitialize\b|AssemblyCleanup\b)")

CHECK_CALL_RE = re.compile(r"(^|\.)(assert\w*|fail\w*|raises|approx|warns|expect)$")
SKIP_CALL_RE = re.compile(r"(^|\.)(skip\w*|skipTest|xfail|importorskip)$")


class GuardError(Exception):
    """A guard could not run: bad input or an environment problem (exit 2)."""


# --------------------------------------------------------------------------------------------- git helpers
def git(args: list[str], cwd: Path, env: dict[str, str] | None = None, check: bool = True) -> str:
    res = subprocess.run(["git", *GIT_SAFE, *args], cwd=cwd, env=env, capture_output=True)
    if check and res.returncode != 0:
        detail = res.stderr.decode(errors="replace").strip()
        raise GuardError(f"git {' '.join(args[:3])} failed: {detail}")
    return res.stdout.decode(errors="replace")


def repo_root(start: Path) -> Path:
    return Path(git(["rev-parse", "--show-toplevel"], cwd=start).strip()).resolve()


def check_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise GuardError(f"invalid round name {name!r}: use letters, digits, '-' or '_' (max 64)")
    return REF_PREFIX + name


def resolve_base(root: Path, round_name: str | None, commit_ish: str | None) -> tuple[str | None, str]:
    """Commit of the base. A round name only ever means refs/rounds/NAME; there is no fallback to a branch."""
    if round_name is not None:
        ref = check_name(round_name)
        found = git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=root, check=False).strip()
        return (found or None), ref
    found = git(["rev-parse", "--verify", "--quiet", f"{commit_ish}^{{commit}}"], cwd=root, check=False).strip()
    return (found or None), f"commit-ish {commit_ish}"


def gitlinks(root: Path, treeish: str) -> set[str]:
    out = git(["ls-tree", "-r", "-z", treeish], cwd=root, check=False)
    return {entry.split("\t", 1)[1] for entry in out.split("\0") if entry.startswith("160000 ")}


def worktree_tree(root: Path) -> str:
    """Tree id of the working tree, built in a throwaway index so the real index is never written."""
    real_index = Path(git(["rev-parse", "--git-path", "index"], cwd=root).strip())
    if not real_index.is_absolute():
        real_index = root / real_index
    fd, tmp_name = tempfile.mkstemp(prefix="round-guard-index-", dir=real_index.parent)
    os.close(fd)
    tmp_index = Path(tmp_name)
    try:
        if real_index.exists():
            shutil.copyfile(real_index, tmp_index)  # read-only use of the real index (stat cache)
        else:
            tmp_index.unlink()
        env = {**os.environ, "GIT_INDEX_FILE": str(tmp_index)}
        try:
            git(["add", "-A", "--", "."], cwd=root, env=env)
        except GuardError as exc:
            if "does not have a commit checked out" in str(exc):
                raise GuardError(f"{exc}\nfix: a nested git repository without commits is in the tree; add it "
                                 "to .gitignore or remove its .git folder, then take the snapshot again") from exc
            raise
        return git(["write-tree"], cwd=root, env=env).strip()
    finally:
        for leftover in (tmp_index, Path(str(tmp_index) + ".lock")):
            unlink_with_retry(leftover)


def unlink_with_retry(path: Path, attempts: int = 10) -> None:
    """Windows may hold a just-written file for a moment (indexer, antivirus); retry before warning."""
    for attempt in range(attempts):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(0.2 * (attempt + 1))
    print(f"WARNING: could not delete the temporary file {path}; delete it by hand", file=sys.stderr)


# ------------------------------------------------------------------------------------------------ snapshot
def cmd_snapshot(args: argparse.Namespace) -> int:
    root = repo_root(Path.cwd())
    ref = check_name(args.name)
    if git(["rev-parse", "--verify", "--quiet", ref], cwd=root, check=False).strip():
        raise GuardError(f"{ref} already exists; snapshots are never overwritten, pick a new round name")
    tree = worktree_tree(root)
    head = git(["rev-parse", "--verify", "--quiet", "HEAD"], cwd=root, check=False).strip()
    links = gitlinks(root, tree)
    new_links = links - (gitlinks(root, head) if head else set())
    if new_links:
        raise GuardError(f"nested repositories would be saved only as a commit pointer: {sorted(new_links)}\n"
                         "fix: add them to .gitignore (or make them proper submodules), then take the snapshot again")
    commit_args = ["commit-tree", tree, "-m", f"round snapshot {args.name} (not a branch commit)"]
    if head:
        commit_args[2:2] = ["-p", head]
    commit = git(commit_args, cwd=root, env={**os.environ, **SNAPSHOT_IDENTITY}).strip()
    # The empty old value makes update-ref fail if the ref appeared after the check above (race guard).
    git(["update-ref", "-m", "round-guard snapshot", ref, commit, ""], cwd=root)
    changed = git(["diff", "--shortstat", head, tree], cwd=root).strip() if head else "no HEAD"
    print(f"SNAPSHOT {ref} commit={commit} tree={tree}")
    print(f"against HEAD: {changed or 'identical to HEAD'}")
    if links:
        print(f"WARNING: submodule contents are not in the snapshot, only their commit: {sorted(links)}")
    return 0


# ----------------------------------------------------------------------------------------------- red-green
def safe_relative(raw: str) -> PurePosixPath:
    """A repo-relative path that cannot leave the repository or name a Windows stream or device."""
    text = raw.replace("\\", "/")
    rel = PurePosixPath(text)
    if not text or rel.is_absolute() or re.match(r"^[A-Za-z]:", text) or text.startswith("//"):
        raise GuardError(f"path must be relative to the repository root: {raw!r}")
    if any(part in ("", ".", "..") for part in rel.parts) or ":" in text:
        raise GuardError(f"path may not contain '.', '..' or ':': {raw!r}")
    return rel


def overlay_files(root: Path, dest: Path, paths: list[str]) -> list[dict[str, str]]:
    copied = []
    for raw in paths:
        rel = safe_relative(raw)
        src = (root / rel).resolve(strict=False)
        if not src.is_relative_to(root) or not src.is_file():
            raise GuardError(f"overlay must be an existing file inside the repository: {raw!r}")
        target = dest / rel  # safe_relative already keeps it under dest
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)  # direction is always repository -> copy
        copied.append({"path": rel.as_posix(), "sha256": sha256_file(src)})
    return copied


def materialize(root: Path, commit: str, scope: list[str], dest: Path) -> None:
    """Write the snapshot's files under `dest` exactly as stored (export-ignore and export-subst do not apply)."""
    pathspec = [safe_relative(s).as_posix() for s in scope]
    index = dest.parent / (dest.name + ".index")
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    try:
        git(["read-tree", commit], cwd=root, env=env)
        names = git(["ls-files", "-z", "--", *pathspec], cwd=root, env=env)
        res = subprocess.run(["git", *GIT_SAFE, "checkout-index", "-z", "--stdin", f"--prefix={dest.as_posix()}/"],
                             cwd=root, env=env, input=names.encode(), capture_output=True)
        if res.returncode != 0:
            raise GuardError(f"could not extract the snapshot: {res.stderr.decode(errors='replace').strip()}")
    finally:
        unlink_with_retry(index)


def run_command(cmd: list[str], cwd: Path, timeout: int) -> tuple[int | None, str]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}  # no __pycache__ left in the working tree
    try:
        res = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"TIMEOUT after {timeout} s"
    except OSError as exc:
        return None, f"could not start {cmd[0]!r}: {exc}"
    return res.returncode, ANSI_RE.sub("", (res.stdout + b"\n" + res.stderr).decode(errors="replace"))


def tail(text: str) -> str:
    return "\n".join(text.strip().splitlines()[-TAIL_LINES:])


def remove_tree(path: Path, parent: Path) -> None:
    """Delete a folder this tool created; refuses anything that is not strictly inside `parent`."""
    resolved = path.resolve(strict=False)
    if resolved == parent or not resolved.is_relative_to(parent):
        raise GuardError(f"refusing to delete {path}: not inside {parent}")

    def make_writable(func, p, _exc):  # read-only files left by tools (for example a .venv)
        os.chmod(p, stat.S_IWRITE)
        func(p)

    shutil.rmtree(resolved, onexc=make_writable)  # junctions are unlinked, never followed


def failure_report(output: str, source_texts: list[str]) -> str:
    """Only what a runner REPORTS as the failure (allow-list), minus text copied from the overlay files.

    Kept: pytest `E` detail lines, the part after ' - ' of pytest `FAILED` lines, exception lines
    (`XxxError: …`), compile errors (`error CS0117: …`, `error TS2339: …`) and the message block of dotnet
    (VSTest and Microsoft.Testing.Platform), Vitest, Jasmine and Karma. Echoed source, stack traces, captured
    stdout, headers and file names never count as the reason.
    """
    source = set()
    for text in source_texts:
        for line in text.splitlines():
            line = line.strip()
            if line:
                source.update((line, line.rstrip(";").rstrip()))  # runners echo the expression without the `;`
    kept = []
    lines = output.splitlines()
    for line in lines:
        compile_error = COMPILE_ERROR_RE.match(line)
        if compile_error:
            kept.append(compile_error.group(1))
            continue
        for pattern in FAILURE_LINE_RES:
            match = pattern.match(line)
            if match:
                kept.append(match.group(1))
                break
    for start, stop, skip in FAILURE_BLOCKS:
        kept.extend(_block_lines(lines, start, stop, skip))
    reasons = []
    for line in kept:
        line = ECHOED_EXPRESSION_RE.sub("", line)
        text = line.strip()
        if text and text not in source and not ECHOED_ASSERT_RE.match(text) and not TEST_IDENTITY_LINE_RE.match(text):
            reasons.append(line)
    return "\n".join(reasons)


def _block_lines(lines: list[str], start: re.Pattern, stop: re.Pattern, skip: re.Pattern | None) -> list[str]:
    """The non-blank lines between each `start` line and the next `stop` line, without repeats within a block."""
    found: list[str] = []
    inside = False
    seen: set[str] = set()
    for line in lines:
        if inside:
            if not stop.search(line):
                text = line.strip()
                if text and not (skip and skip.search(line)) and text not in seen and len(seen) < MAX_BLOCK_LINES:
                    seen.add(text)
                    found.append(text)
                continue
            inside = False
        if start.search(line):
            inside, seen = True, set()
    return found


@functools.lru_cache(maxsize=1)
def compile_code_samples() -> tuple[str, ...]:
    """Every compile error a code-only pattern could match (`CS0001`-`CS9999`, `TS1000`-`TS19999`), built on the
    first call of `generic_match` and kept: not at import, so the other subcommands do not pay for it."""
    return (*(f"error CS{n:04d}: x" for n in range(1, 10000)), *(f"error TS{n}: x" for n in range(1000, 20000)))


def generic_match(expect: re.Pattern, test_names: list[str]) -> str | None:
    """A typical failure line or a test name that the pattern also matches, if any."""
    samples = (*FAILURE_SAMPLES, *compile_code_samples(), *test_names, *(f"FAILED tests/test_x.py::{n}" for n in test_names))
    for sample in samples:
        if expect.search(sample):
            return sample
    return None


def overlay_test_names(root: Path, paths: list[str]) -> list[str]:
    names = []
    for raw in paths:
        src = (root / safe_relative(raw)).resolve(strict=False)
        if src.is_relative_to(root) and src.is_file():
            text = src.read_text(encoding="utf-8", errors="replace")
            names += [a or b for a, b in TEST_NAME_RE.findall(text)]
            names += [src.name, src.stem]  # file names show up in runner headers and test ids
    return names


def red_green_verdict(old: tuple[int | None, str], new: tuple[int | None, str], expect: re.Pattern,
                      sources: list[str]) -> str:
    old_code, old_out = old
    new_code, new_out = new
    if old_code is None or new_code is None:
        return "NOT VERIFIABLE: a run did not finish (timeout or the command could not start)"
    for label, text in (("code before the fix", old_out), ("current code", new_out)):
        found = NO_TESTS_RE.search(text)
        if found and not TESTS_RAN_RE.search(text):  # exit 0 here would look green; a nonzero exit is no real red
            return (f"NO TESTS RAN: the run on the {label} executed no tests "
                    f"({found.group(0).strip()!r}); check the test filter or the test path")
    if old_code == 0:
        return "NOT RED: the test passes on the code before the fix, so it does not prove the fix"
    if not expect.search(failure_report(old_out, sources)):
        if expect.search(old_out):
            return ("AMBIGUOUS REASON: --expect matches the output, but not a line where the runner reports the "
                    "failure (echoed source, captured output or a header)")
        return "RED FOR ANOTHER REASON: the old run failed, but not with the expected reason"
    if new_code != 0:
        return "NOT GREEN: the test still fails on the current code"
    unproven = skipped_regression(old_out, new_out)
    if unproven:
        return (f"REGRESSION SKIPPED: {unproven}; a skipped or missing test is not green. Check skip decorators, "
                "conditions and the test filter, so the regression test runs and passes on the current code")
    return "RED-GREEN OK"


def is_inside(path: Path, root: Path) -> bool:
    r"""True when `path` is `root` or below it, by name or by file identity of any existing ancestor.

    The identity check catches every alias of the repository (CWE-41): '\\?\' and '\\.\' prefixes, junctions,
    8.3 short names, case and trailing dots.
    """
    if path.is_relative_to(root):
        return True
    return any(anc.exists() and os.path.samefile(anc, root) for anc in (path, *path.parents))


def check_report_path(raw: str | None, root: Path) -> Path | None:
    if not raw:
        return None
    path = Path(raw).resolve(strict=False)
    if is_inside(path, root):
        raise GuardError(f"--report must be outside the repository (it would change the working tree): {raw}")
    if path.exists():
        raise GuardError(f"--report already exists and is never overwritten: {raw}")
    if not path.parent.is_dir():
        raise GuardError(f"--report folder does not exist: {path.parent}")
    return path


def cmd_red_green(args: argparse.Namespace) -> int:
    root = repo_root(Path.cwd())
    if not args.cmd:
        raise GuardError("give the test command after '--'")
    workdir = Path(args.workdir).resolve(strict=False)
    if not workdir.is_dir():
        raise GuardError(f"--workdir must be an existing folder: {args.workdir} (create it first)")
    report_path = check_report_path(args.report, root)
    run_cwd = safe_relative(args.cwd) if args.cwd else PurePosixPath(".")
    commit, base_label = resolve_base(root, args.base, args.base_commit)
    report: dict[str, object] = {
        "base": base_label, "commit": commit, "command": args.cmd, "expect": args.expect,
        "cwd": run_cwd.as_posix(), "time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    if commit is None:
        report["verdict"] = f"NOT VERIFIABLE: {base_label} does not exist; the code before the fix was not saved"
        return finish(report, report_path, 2)
    try:
        expect = re.compile(args.expect)
    except re.error as exc:
        raise GuardError(f"--expect is not a valid regular expression: {exc}") from exc
    generic = generic_match(expect, overlay_test_names(root, args.overlay))
    if generic:
        raise GuardError(f"--expect {args.expect!r} also matches the generic text {generic!r}; use the message, "
                         "value or exception detail that only this defect produces")
    copy = Path(tempfile.mkdtemp(prefix="red-green-", dir=workdir))
    try:
        materialize(root, commit, args.scope, copy)
        report["overlay"] = overlay_files(root, copy, args.overlay)
        sources = [(root / item["path"]).read_text(encoding="utf-8", errors="replace") for item in report["overlay"]]
        old = run_command(args.cmd, copy / run_cwd, args.timeout)
        new = run_command(args.cmd, root / run_cwd, args.timeout)
        verdict = red_green_verdict(old, new, expect, sources)
        report.update({"old_exit": old[0], "old_tail": tail(old[1]), "new_exit": new[0],
                       "new_tail": tail(new[1]), "verdict": verdict})
    finally:
        cleanup(copy, workdir, args.keep)
    code = 0 if report.get("verdict") == "RED-GREEN OK" else 2 if str(report.get("verdict")).startswith("NOT VERIFIABLE") else 1
    return finish(report, report_path, code)


def cleanup(copy: Path, workdir: Path, keep: bool) -> None:
    if keep:
        print(f"copy kept at {copy}")
        return
    try:
        remove_tree(copy, workdir)
    except OSError as exc:  # a process still holds a file; the verdict stands, the copy is left for later
        print(f"WARNING: could not delete the temporary copy {copy} ({exc}); delete it by hand", file=sys.stderr)


def finish(report: dict[str, object], report_path: Path | None, code: int) -> int:
    for key in ("old_tail", "new_tail"):
        if key in report:
            print(f"--- {key} ---\n{report[key]}")
    print(f"BASE: {report['base']} commit={report['commit']}")
    print(f"VERDICT: {report['verdict']}")
    if report_path:
        with report_path.open("x", encoding="utf-8") as handle:  # create only, never overwrite
            json.dump(report, handle, indent=2, ensure_ascii=False)
    return code


# ------------------------------------------------------------------------------------------- seal / verify
def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def folder_hashes(folder: Path, seal: Path) -> dict[str, str]:
    hashes = {}
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder)
        if "__pycache__" in rel.parts or path.suffix == ".pyc" or path == seal:
            continue
        if path.is_file():  # follows junctions and links, so a change behind one is a CHANGED file
            hashes[rel.as_posix()] = sha256_file(path)
        elif path.is_symlink() or path.is_junction():
            hashes[rel.as_posix()] = "link:" + os.readlink(path)
    return hashes


def files_digest(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def compare(sealed: dict[str, str], current: dict[str, str]) -> list[tuple[str, str]]:
    out = []
    for name in sorted(set(sealed) | set(current)):
        if name not in current:
            out.append(("MISSING", name))
        elif name not in sealed:
            out.append(("NEW", name))
        elif current[name] != sealed[name]:
            out.append(("CHANGED", name))
    return out


def cmd_seal(args: argparse.Namespace) -> int:
    folder = Path(args.folder).resolve(strict=True)
    seal_path = folder / SEAL_FILE
    previous = json.loads(seal_path.read_text(encoding="utf-8")) if seal_path.exists() else None
    files = folder_hashes(folder, seal_path)
    history, accepted = [], sorted(args.accept)
    if previous:
        if not args.reason:
            raise GuardError("the folder is already sealed; a new version needs --reason")
        if files_digest(previous.get("files", {})) != previous.get("digest"):
            raise GuardError("the current seal was edited by hand; restore it before sealing a new version")
        diffs = compare(previous.get("files", {}), files)
        unreviewed = [f"{kind} {name}" for kind, name in diffs if kind != "NEW" and name not in accepted]
        if unreviewed:
            raise GuardError("files changed since the last seal: " + ", ".join(unreviewed) +
                             "\nreview each one and pass --accept <file> for it, or restore it")
        history = previous.get("history", []) + [
            {k: previous.get(k) for k in ("version", "sealed_at", "reason", "digest")}
        ]
    seal = {
        "version": (previous or {}).get("version", 0) + 1,
        "sealed_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "reason": args.reason or "first seal",
        "accepted_changes": accepted,
        "digest": files_digest(files),
        "files": files,
        "history": history,
    }
    seal_path.write_text(json.dumps(seal, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"SEALED v{seal['version']} files={len(files)} digest={seal['digest']}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    if not args.digest:
        print("UNANCHORED: --digest is mandatory; without the digest handed over, a reseal would pass unnoticed")
        return 2
    folder = Path(args.folder).resolve(strict=True)
    seal_path = folder / SEAL_FILE
    if not seal_path.exists():
        print(f"MISSING {SEAL_FILE}: the sealed attack folder lost its seal")
        print("VERIFY: FAILED")
        return 1
    seal = json.loads(seal_path.read_text(encoding="utf-8"))
    sealed = seal.get("files", {})
    problems = []
    if files_digest(sealed) != seal.get("digest"):
        problems.append("the seal file was edited by hand (its file list does not match its digest)")
    if args.digest != seal.get("digest"):
        problems.append(f"seal digest {seal.get('digest')} is not the one handed over ({args.digest})")
    current = folder_hashes(folder, seal_path)
    problems += [f"{kind} {name}" + (" (not sealed)" if kind == "NEW" else "") for kind, name in compare(sealed, current)]
    for line in problems:
        print(line)
    print(f"VERIFY v{seal.get('version')}: {'FAILED' if problems else 'OK'} ({len(current)} files)")
    return 1 if problems else 0


# -------------------------------------------------------------------------------------------- assert-diff
def show(root: Path, treeish: str, path: str) -> str | None:
    res = subprocess.run(["git", *GIT_SAFE, "show", f"{treeish}:{path}"], cwd=root, capture_output=True)
    return res.stdout.decode(errors="replace") if res.returncode == 0 else None


def is_test_path(path: str) -> bool:
    return bool(TEST_PATH_RE.search(path))


def changed_files(root: Path, base: str, head: str, paths: list[str]) -> list[tuple[str, str, str]]:
    """(status letter, old path, new path) for every change, with renames detected."""
    out = git(["diff", "--name-status", "-z", "-M", base, head, "--", *paths], cwd=root)
    parts, entries, i = out.split("\0"), [], 0
    while i < len(parts) and parts[i]:
        status = parts[i][0]
        if status in "RC":
            entries.append((status, parts[i + 1], parts[i + 2]))
            i += 3
        else:
            entries.append((status, parts[i + 1], parts[i + 1]))
            i += 2
    return entries


class Facts:
    """Checks, decorators and early exits of one function in a Python test file."""

    def __init__(self) -> None:
        self.checks: collections.Counter[str] = collections.Counter()
        self.skips: collections.Counter[str] = collections.Counter()
        self.decorators: list[str] = []
        self.early_exit = False
        self.source = ""  # normalized code of the whole function (ast.unparse ignores comments and layout)
        self.statements: collections.Counter[str] = collections.Counter()  # module or class level code


def check_text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Assert):
        return "assert " + ast.unparse(node.test) + (", " + ast.unparse(node.msg) if node.msg else "")
    if isinstance(node, ast.Call) and CHECK_CALL_RE.search(ast.unparse(node.func)):
        return ast.unparse(node)
    return None


def skip_text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call) and SKIP_CALL_RE.search(ast.unparse(node.func)):
        return ast.unparse(node)
    if isinstance(node, ast.Raise) and node.exc is not None and "Skip" in ast.unparse(node.exc):
        return "raise " + ast.unparse(node.exc)
    return None


def own_nodes(node: ast.AST):
    """Nodes of a function body without descending into nested functions or classes."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield child
        yield from own_nodes(child)


def has_check(stmt: ast.AST) -> bool:
    return check_text(stmt) is not None or any(check_text(n) for n in own_nodes(stmt))


def exits_early(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """A return, raise or skip before the first check makes the checks after it dead code."""
    for stmt in func.body:
        if has_check(stmt):
            return False
        nodes = [stmt, *own_nodes(stmt)]
        if any(isinstance(n, (ast.Return, ast.Raise)) or skip_text(n) for n in nodes):
            return True
    return False


def collect(item: Facts, node: ast.AST) -> None:
    for n in own_nodes(node):
        if text := check_text(n):
            item.checks[text] += 1
        elif text := skip_text(n):
            item.skips[text] += 1


def python_facts(source: str) -> dict[str, Facts]:
    tree = ast.parse(source)
    facts: dict[str, Facts] = {}
    module = Facts()
    module.statements.update(level_statements(tree))
    collect(module, tree)
    facts["<module>"] = module

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                item = Facts()
                item.decorators = [ast.unparse(d) for d in child.decorator_list] + [ast.unparse(b) for b in child.bases]
                item.statements.update(level_statements(child))
                facts[prefix + child.name + " (class)"] = item
                visit(child, prefix + child.name + ".")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                item = Facts()
                collect(item, child)
                item.decorators = [ast.unparse(d) for d in child.decorator_list]
                item.early_exit = exits_early(child)
                item.source = ast.unparse(child)
                facts[prefix + child.name] = item
                visit(child, prefix + child.name + ".")

    visit(tree, "")
    return facts


def level_statements(node: ast.Module | ast.ClassDef) -> list[str]:
    """Module or class level code other than definitions, imports and docstrings (constants, marks, patches)."""
    skip = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)
    return [ast.unparse(stmt) for stmt in node.body if not isinstance(stmt, skip)
            and not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))]


DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)
SPECIAL_NAMES = {"pytestmark", "collect_ignore", "collect_ignore_glob", "pytest_plugins"}
STATE_CALL_RE = re.compile(r"(^|\.)(setattr|setdefault|update|patch\w*|monkeypatch\w*|putenv|chdir|register\w*|"
                           r"install\w*|addopts|configure)$|environ")


def is_docstring(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)


def reaches_outside(stmt: ast.stmt) -> bool:
    """Module-level code in a NEW test file that can change other tests or the environment.

    A plain `NAME = value` (or a type alias) only defines something for that file and is not listed, unless
    NAME is one pytest reads or the value calls something that changes state.
    """
    if isinstance(stmt, ast.TypeAlias):
        return False
    if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        if all(isinstance(t, ast.Name) and t.id not in SPECIAL_NAMES for t in targets):
            value = stmt.value
            return value is not None and any(isinstance(n, ast.Call) and STATE_CALL_RE.search(ast.unparse(n.func))
                                             for n in ast.walk(value))
    return True


def is_fixture(facts: "Facts") -> bool:
    return any("fixture" in d for d in facts.decorators)


def python_findings(path: str, old: str | None, new: str,
                    base_fixtures: frozenset[str] = frozenset()) -> list[tuple[str, str, str]]:
    """Conservative by design: only new test functions are clean; everything else that can change how tests
    run is listed, with the specific kind when known.

    Existing code: any change. New code (also in a NEW file): module-level code, a new conftest, `pytest_*`
    hooks, autouse fixtures and fixtures that take the name of one that already existed (`base_fixtures`).
    """
    before, after = (python_facts(old) if old is not None else {}), python_facts(new)
    findings: list[tuple[str, str, str]] = []
    if old is None:  # a new file
        if PurePosixPath(path).name == "conftest.py":
            findings.append((path, "NEW CONFTEST", "a new conftest changes how every test below it runs"))
        tree = ast.parse(new)
        for stmt in tree.body:
            if not isinstance(stmt, DEFINITIONS) and not is_docstring(stmt) and reaches_outside(stmt):
                findings.append((f"{path}::<module>", "MODULE CODE ADDED", ast.unparse(stmt)))
    for name, was in before.items():
        now = after.get(name)
        where = f"{path}::{name}"
        if now is None:
            if was.checks or name.split(".")[-1].startswith("test"):
                findings.append((where, "TEST REMOVED", f"{sum(was.checks.values())} check(s)"))
            continue
        specific = len(findings)
        lost, gained = was.checks - now.checks, now.checks - was.checks
        for text in lost.elements():
            findings.append((where, "CHANGED" if gained else "REMOVED", text))
        for text in (now.skips - was.skips).elements():
            findings.append((where, "SKIP ADDED", text))
        if was.decorators != now.decorators:
            gone = [d for d in was.decorators if d not in now.decorators] or ["(order)"]
            added = [d for d in now.decorators if d not in was.decorators]
            findings.append((where, "DECORATOR CHANGED", f"{gone} -> {added}"))
        if now.early_exit and not was.early_exit:
            findings.append((where, "EARLY EXIT ADDED", "return or raise before the first check"))
        for text in (was.statements - now.statements).elements():
            findings.append((where, "MODULE CODE CHANGED", f"removed: {text}"))
        for text in (now.statements - was.statements).elements():
            findings.append((where, "MODULE CODE CHANGED", f"added: {text}"))
        if len(findings) == specific and was.source != now.source:
            findings.append((where, "TEST CODE CHANGED", "the body changed: checks may now be wrapped, "
                                                         "conditional or unreachable"))
    for name, now in after.items():
        if name in before:
            continue
        where, short = f"{path}::{name}", name.split(".")[-1]
        if short.startswith("pytest_"):
            findings.append((where, "COLLECTION HOOK", "a new pytest hook can deselect or alter other tests"))
        if any("autouse" in d for d in now.decorators):
            findings.append((where, "AUTOUSE FIXTURE", "a new autouse fixture runs around other tests"))
        if is_fixture(now) and short in base_fixtures:
            findings.append((where, "FIXTURE OVERRIDE", "takes the name of an existing fixture used by other tests"))
    return findings


def fixture_names(root: Path, treeish: str) -> frozenset[str]:
    """Names of every fixture defined in a Python test file of a tree."""
    names = set()
    for path in git(["ls-tree", "-r", "--name-only", treeish], cwd=root).splitlines():
        if path.endswith(".py") and is_test_path(path):
            try:
                facts = python_facts(show(root, treeish, path) or "")
            except SyntaxError:
                continue
            names |= {key.split(".")[-1] for key, item in facts.items() if is_fixture(item)}
    return frozenset(names)


def parse_diff(diff: str) -> list[dict[str, object]]:
    """Group a -U0 diff into hunks with removed (old line, text) and added (new line, text) entries."""
    hunks: list[dict[str, object]] = []
    path = ""
    in_header = False  # `---` and `+++` are file headers only between `diff --git` and the first `@@`
    for line in diff.split("\n"):  # not splitlines(): it also breaks on U+2028, \x0c, \x85… inside a content line
        if line.startswith("diff --git "):
            in_header = True
        elif in_header and line.startswith("--- "):
            path = line[6:] if line.startswith("--- a/") else ""
        elif in_header and line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else path
        elif line.startswith("@@"):
            in_header = False
            match = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", line)
            hunks.append({"path": path, "old": int(match.group(1)) if match else 0,
                          "new": int(match.group(2)) if match else 0, "removed": [], "added": []})
        elif hunks and line.startswith("-"):
            hunks[-1]["removed"].append((hunks[-1]["old"] + len(hunks[-1]["removed"]), line[1:]))
        elif hunks and line.startswith("+"):
            hunks[-1]["added"].append((hunks[-1]["new"] + len(hunks[-1]["added"]), line[1:]))
    return hunks


def regex_findings(hunks: list[dict[str, object]]) -> list[tuple[str, str, str]]:
    """Text fallback for test code the standard library cannot parse (JS/TS, C#) in an EXISTING test file.

    Every removed or changed line is listed (assertion lines get a specific kind). Every run (hunk) of ADDED lines
    is listed ONCE as "TEST LINES ADDED", whatever it holds (blank lines included): nothing here reads comments, strings or keywords to
    decide, because a text scan cannot tell code from a comment or a string. The labels in the detail (SKIP,
    FOCUS, ASSERTION, ASSEMBLY SETUP, BYPASS) are hints for the person who declares the block.
    """
    findings = []
    for hunk in hunks:
        added_texts = {t.strip() for _, t in hunk["added"]}
        replaced = any(ASSERT_RE.search(t) for _, t in hunk["added"])
        for line_no, text in hunk["removed"]:
            if text.strip() and text.strip() in added_texts:  # a blank line is content (inside a multi-line string)
                continue
            kind = ("CHANGED" if replaced else "REMOVED") if ASSERT_RE.search(text) else "TEST CODE CHANGED"
            findings.append((f"{hunk['path']}:{line_no}", kind, text.strip()))
        added = hunk["added"]
        if added:  # a blank line is content too: inside a multi-line string it changes the expected value
            first, last = added[0][0], added[-1][0]
            span = f"{first}-{last}" if last != first else str(first)
            snippet = next((t.strip() for _, t in added if t.strip()), "(blank lines)")
            labels = run_labels(chr(10).join(t for _, t in added))
            detail = (f"[{', '.join(labels)}] " if labels else "") + snippet
            findings.append((f"{hunk['path']}:{span} (new)", "TEST LINES ADDED", detail))
    return findings


PAGE_WORDS_RE = re.compile(r"\b(?:take|limit|top|first)\s*:|\b(?:Take|Top)\s*=")  # a page word used as a KEY, not in a title
JS_PAGE_SKIP_RE = re.compile(r"\bskip\s*:\s*\d+\b")
CS_PAGE_SKIP_RE = re.compile(r"\bSkip\s*=\s*\d+")


def strip_pagination(text: str) -> str:
    """Remove a number given to `skip` when the line is clearly a query: `{ skip: 10, take: 5 }`, or C#
    `Skip = 10` outside an attribute (an xUnit `Skip` is a string). `{ skip: 1 }` alone is a real Vitest skip."""
    if PAGE_WORDS_RE.search(text):
        text = JS_PAGE_SKIP_RE.sub(" ", text)
    if "[" not in text:
        text = CS_PAGE_SKIP_RE.sub(" ", text)
    return text


def marker_findings(where: str, text: str) -> list[tuple[str, str, str]]:
    """A skip or a focus written on one line of JS/TS or C# test code."""
    found = []
    if FOCUS_RE.search(text):
        found.append((where, "FOCUS ADDED", text.strip()))
    if SKIP_RE.search(strip_pagination(text)):
        found.append((where, "SKIP ADDED", text.strip()))
    return found


def run_labels(text: str) -> list[str]:
    """Hints about a run of added lines (the regexes decide nothing else): what it contains that matters."""
    labels = []
    if SKIP_RE.search(strip_pagination(text)):
        labels.append("SKIP")
    if FOCUS_RE.search(text):
        labels.append("FOCUS")
    if ASSERT_RE.search(text):
        labels.append("ASSERTION")
    if ASSEMBLY_SETUP_RE.search(text):
        labels.append("ASSEMBLY SETUP")
    if BYPASS_RE.search(text):
        labels.append("BYPASS")
    return labels


def canonical_xml(element: ET.Element) -> tuple:
    """Tag, attributes, text and children of an XML element, ignoring layout and comments."""
    return (element.tag, tuple(sorted(element.attrib.items())), (element.text or "").strip(),
            tuple(canonical_xml(child) for child in element))


def test_settings(name: str, text: str) -> dict[str, object] | None:
    """The whole part of a config file that decides which tests run and how; None if it cannot be parsed
    (then any change to the file counts). Comparing whole sections avoids a list of 'dangerous' keys."""
    base = PurePosixPath(name).name
    try:
        if base == "pyproject.toml":
            data = tomllib.loads(text)
            return {"tool.pytest": data.get("tool", {}).get("pytest"),
                    "project.entry-points.pytest11": data.get("project", {}).get("entry-points", {}).get("pytest11")}
        if base in ("pytest.toml", ".pytest.toml"):  # pytest 9 native config files
            return {"pytest": tomllib.loads(text).get("pytest")}
        if base in ("pytest.ini", "tox.ini", "setup.cfg"):
            parser = configparser.ConfigParser(interpolation=None)
            parser.read_string(text)
            return {s: dict(parser[s]) for s in ("pytest", "tool:pytest") if parser.has_section(s)}
        if base == "package.json":
            data = json.loads(text) if text.strip() else {}
            return {**{k: data.get(k) for k in ("jest", "vitest", "mocha", "ava")},
                    "scripts.test": data.get("scripts", {}).get("test")}
        if base == "angular.json":  # only the `test` target of each project decides which tests run
            projects = (json.loads(text) if text.strip() else {}).get("projects", {})
            return {name: (project.get("architect") or project.get("targets") or {}).get("test")
                    for name, project in projects.items()}
        if base in WHOLE_JSON_CONFIGS or base.endswith(".slnf"):
            return {"json": json.loads(text) if text.strip() else None}
        if base.endswith(XML_CONFIG_SUFFIXES):  # layout and comments do not count; any element or value does
            return {"xml": canonical_xml(ET.fromstring(text))}
    except (tomllib.TOMLDecodeError, configparser.Error, json.JSONDecodeError, AttributeError, TypeError,
            ET.ParseError):
        return None
    return None


def is_judged_by_config(path: str) -> bool:
    """True for a file `config_findings` compares (so `file_findings` must not list it a second time)."""
    name = PurePosixPath(path).name
    matches = any(fnmatch.fnmatchcase(path, pat) or fnmatch.fnmatchcase(path, "*/" + pat) for pat in TEST_CONFIG_FILES)
    return (name.endswith(".csproj") and is_test_config(path)) or matches


def is_test_config(path: str) -> bool:
    """A .csproj counts only inside a test project; every other pattern of TEST_CONFIG_FILES always counts."""
    if path.endswith(".csproj"):
        return is_test_path(path) or bool(re.search(r"Tests?\.csproj$", path))
    return True


def config_findings(root: Path, base: str, head: str) -> list[tuple[str, str, str]]:
    specs = [f":(glob)**/{name}" for name in (*TEST_CONFIG_FILES, "*.csproj")]
    findings = []
    for status, old_path, new_path in changed_files(root, base, head, specs):
        if not (is_test_config(old_path) or is_test_config(new_path)):
            continue
        old_text = "" if status == "A" else (show(root, base, old_path) or "")
        new_text = "" if status == "D" else (show(root, head, new_path) or "")
        before, after = test_settings(old_path, old_text), test_settings(new_path, new_text)
        if status == "A":
            findings.append((new_path, "TEST CONFIG ADDED", "a new config file can change which tests run or how"))
        elif before is None or after is None:
            findings.append((new_path, "TEST CONFIG CHANGED", "the file changed (it is compared as a whole)"))
        elif before != after:
            keys = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
            findings.append((new_path, "TEST CONFIG CHANGED", f"test settings changed: {keys}"))
    return findings


def file_findings(root: Path, base: str, head: str, entry: tuple[str, str, str],
                  base_fixtures: frozenset[str] = frozenset()) -> list[tuple[str, str, str]]:
    status, old_path, new_path = entry
    if not (is_test_path(old_path) or is_test_path(new_path)):
        return []
    if status == "A":  # a new file: what can change how OTHER tests run
        text = show(root, head, new_path) if PurePosixPath(new_path).suffix in CODE_SUFFIXES else None
        if text is None:
            return []
        if not new_path.endswith(".py"):  # JS/TS, C#: a focus in a new file still skips every other test
            return [(f"{new_path}:{n}", kind, detail) for n, line in enumerate(text.splitlines(), 1)
                    for _, kind, detail in marker_findings("", line)
                    + ([("", "ASSEMBLY SETUP ADDED", line.strip())] if ASSEMBLY_SETUP_RE.search(line) else [])]
        try:
            return python_findings(new_path, None, text, base_fixtures)
        except SyntaxError:
            return [(new_path, "UNPARSABLE TEST FILE", "a new test file that Python cannot parse")]
    is_code = PurePosixPath(old_path).suffix in CODE_SUFFIXES
    findings = []
    if status == "D":
        return [(old_path, "TEST FILE DELETED" if is_code else "REFERENCE DELETED", "")]
    if status in "RC" and old_path != new_path:
        findings.append((f"{old_path} -> {new_path}", "TEST FILE MOVED", "a renamed test may stop being collected"))
    if not is_code:
        if status != "D" and is_judged_by_config(new_path):
            return findings  # config_findings reports it, ignoring layout and comments
        return findings + [(new_path, "REFERENCE CHANGED", "non-code file under tests (golden, data, snapshot)")]
    old_text, new_text = show(root, base, old_path), show(root, head, new_path)
    if old_text is None or new_text is None:
        return findings
    if old_path.endswith(".py"):
        try:
            return findings + python_findings(new_path, old_text, new_text, base_fixtures)
        except SyntaxError:
            pass  # fall back to the text comparison below
    diff = git(["diff", "-U0", "--no-color", "--no-ext-diff", "-M", "--text", "--no-textconv", base, head, "--", old_path, new_path], cwd=root)
    return findings + regex_findings(parse_diff(diff))


def assertion_count(root: Path, treeish: str, paths: list[str]) -> int:
    """Assertion lines in the test files of a tree (informative)."""
    names = [n for n in git(["ls-tree", "-r", "--name-only", treeish, "--", *paths], cwd=root).splitlines()
             if is_test_path(n) and PurePosixPath(n).suffix in CODE_SUFFIXES]
    total = 0
    for name in names:
        text = show(root, treeish, name) or ""
        total += sum(1 for line in text.splitlines() if ASSERT_RE.search(line))
    return total


def cmd_assert_diff(args: argparse.Namespace) -> int:
    root = repo_root(Path.cwd())
    base, label = resolve_base(root, args.base, args.base_commit)
    if base is None:
        print(f"NOT VERIFIABLE: {label} does not exist")
        return 2
    head = resolve_base(root, None, args.head)[0] if args.head else worktree_tree(root)
    if head is None:
        raise GuardError(f"--head {args.head!r} does not exist")
    paths = [safe_relative(p).as_posix() for p in args.paths] or ["."]
    findings = []
    base_fixtures = fixture_names(root, base)
    for entry in changed_files(root, base, head, paths):
        findings += file_findings(root, base, head, entry, base_fixtures)
    findings += config_findings(root, base, head)
    print(f"BASE: {label} commit={base}")
    print("| Where | Kind | Detail |\n|---|---|---|")
    for where, kind, text in findings:
        print(f"| {where} | {kind} | `{text[:140]}` |")
    print(f"assertion lines in test files: {assertion_count(root, base, paths)} -> {assertion_count(root, head, paths)}")
    print(f"ASSERT-DIFF: {len(findings)} finding(s) to declare and justify" if findings else "ASSERT-DIFF: clean")
    return 1 if findings else 0


# --------------------------------------------------------------------------------------------------- main
def add_base_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--base", help="round name: only refs/rounds/NAME is used, never a branch")
    group.add_argument("--base-commit", help="explicit commit-ish, when there is no round snapshot")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    snap = sub.add_parser("snapshot", help="save the working tree as refs/rounds/NAME")
    snap.add_argument("name")
    snap.set_defaults(func=cmd_snapshot)

    rg = sub.add_parser("red-green", help="prove a test fails before the fix and passes after it")
    add_base_options(rg)
    rg.add_argument("--expect", required=True, help="regex the OLD run must report: specific to this defect")
    rg.add_argument("--workdir", required=True, help="existing folder for the temporary copy")
    rg.add_argument("--scope", action="append", default=[], help="repo-relative path to extract (repeatable)")
    rg.add_argument("--overlay", action="append", default=[], help="current file copied over the old code")
    rg.add_argument("--cwd", help="repo-relative folder where the command runs")
    rg.add_argument("--timeout", type=int, default=1800)
    rg.add_argument("--report", help="new JSON file outside the repository for the evidence")
    rg.add_argument("--keep", action="store_true", help="keep the temporary copy for inspection")
    rg.add_argument("cmd", nargs=argparse.REMAINDER, help="-- then the test command")
    rg.set_defaults(func=cmd_red_green)

    seal = sub.add_parser("seal", help="seal the reviewer's attack folder")
    seal.add_argument("folder")
    seal.add_argument("--reason", help="required to replace an existing seal")
    seal.add_argument("--accept", action="append", default=[], help="a changed or missing file the reviewer accepts")
    seal.set_defaults(func=cmd_seal)

    ver = sub.add_parser("verify", help="check the attack folder against its seal")
    ver.add_argument("folder")
    ver.add_argument("--digest", help="digest handed over by the reviewer or the orchestrator (mandatory)")
    ver.set_defaults(func=cmd_verify)

    ad = sub.add_parser("assert-diff", help="list weakened, removed, skipped or deselected tests since a snapshot")
    add_base_options(ad)
    ad.add_argument("--head", help="commit-ish to compare; default is the current working tree")
    ad.add_argument("--paths", nargs="*", default=[])
    ad.set_defaults(func=cmd_assert_diff)
    return parser


def main(argv: list[str] | None = None) -> int:
    # Test output can carry any character (e.g. accented characters); a cp1252 console must not crash the report.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args(argv)
    if getattr(args, "cmd", None) and args.cmd[0] == "--":
        args.cmd = args.cmd[1:]
    try:
        return args.func(args)
    except (GuardError, OSError) as exc:
        print(f"ERROR: {exc}")  # on both streams: callers may read either one
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
