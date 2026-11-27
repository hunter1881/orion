---
name: correction-round
description: "Locks for a correction round between worker and reviewer. Covers the snapshot of the code before fixing, the red-green test of each fix, the seal of the attack scripts and the control of loosened, removed, skipped or deselected tests. Use when fixing findings of a review, when re-reviewing a fix or when orchestrating that round."
---

# Correction round with locks

**Why it exists:** in the audit of 2026-11-12 three holes appeared:
- nobody proved that the test of a fix failed with the previous code, and that code was not even saved;
- the worker adapted the reviewer's scripts;
- an assertion was removed without declaring it.

**Tool:** `python -I ${CLAUDE_SKILL_DIR}/scripts/round_guard.py <subcommand>`.
- Uses only the standard library.
- Never writes to the working tree, the real index or the branches.
- Its tests are in `scripts/test_round_guard.py`.

Exit codes: `0` passes, `1` the lock fails, `2` not verifiable or incorrect use.

## What it applies to (according to risk)
| Change | Red-green | Attack seal | Test control |
|---|---|---|---|
| Blocking or major finding that changes behavior (bug, security, data, cache, concurrency) | Mandatory, one per finding | Yes | Yes |
| Minor finding that changes behavior | Recommended; the reviewer verifies at least one | Yes | Yes |
| New feature | Does not apply (there is no "before"); mutants are used | Yes | Yes |
| Documentation, style or names | No | — | Yes |

## Who does what
**Orchestrator:**
- Before sending the corrections, runs `snapshot <stage>-r<N>`, which saves the code as delivered by round N.
- Gives the worker and the reviewer the ref, the commit id of the snapshot and the digest of the seal.
- If there is no snapshot, the red of that round is **"not verifiable"** and it is said so. It is not reconstructed or invented.
- Sends the round to the same worker, unless that worker's context is above ~250k tokens: then to a **fresh** worker, with the snapshot ref, the findings, the sealed scripts and the stage state file (skill `orion:orchestrate-stages`, step 4).

**Reviewer**, when closing each review:
- Saves that round's scripts in its own subfolder, `<attacks>/<stage>-r<N>/`.
- Seals it with `seal` and gives the digest.
- For a new version it uses `seal --reason "..." --accept <file>`, once for each changed or missing file it reviewed. Without `--accept`, `seal` refuses to cover up changes made by others.

**Worker:**
1. **Never runs `snapshot` or `seal`.** If no snapshot was given, its red is "not verifiable".
2. Reproduces each finding with the reviewer's script, **as is**. If the script is wrong, it does not edit it: it writes the reason and leaves the proposed version in its own folder.
3. Writes the regression test, fixes and runs `red-green --base <round>`.
   - `--expect` is the message, value or detail that **only this defect** produces, for example `"STALE ENTRY KEPT"` or `"-1 != 5"`.
   - The tool rejects a generic pattern (`AssertionError`, `Error`, `FAILED`…).
   - If the pattern appears only in the code that the traceback prints, the result is "AMBIGUOUS REASON".
4. Runs the tests of the touched area; the orchestrator runs the full suite once after the round (skill `orion:risk-levels`, Which tests to run).
5. Runs `assert-diff --base <round>` and declares each line that comes out.
6. Delivers these two tables:

| Finding | Test (file::name) | `red-green` command | Verdict | Expected reason (`--expect`) |
|---|---|---|---|---|

| Where | Type (what `assert-diff` printed) | Why | Which test now covers that behavior |
|---|---|---|---|

**Reviewer**, in the re-review:
1. Runs `verify <subfolder> --digest <digest>`. Without a digest it does not verify: it gives UNANCHORED.
2. For each blocking or major finding, runs `red-green` itself and compares the base commit with the one the orchestrator passed.
3. Reads each new test: it has to go through the real path and not just confirm that something new exists.
4. Runs `assert-diff` and compares with the declared table.
5. Mutants of the fix (High risk: the reviewer runs them, once; at Medium the worker already did): `orion-mutate --base <snapshot ref>` (Python, C# and JavaScript/TypeScript; it picks the engine from the changed files), so only the lines the fix touched are mutated. Mutants are run ONLY with `orion-mutate`, never with hand-written mutation scripts or loops that re-run the full suite (they took 23-35 min). It runs in parallel (`--jobs`) and is capped per review (`--max-mutants`, default 30; it prints how many candidates the cap skipped). A reviewer never raises `--max-mutants` on its own: only the orchestrator decides that, in the assignment; report the skipped count instead. Every survivor is a finding unless it is an equivalent mutant, which is named as such. Exit 2 "tests import the project, not the copy" is a finding about the project's test setup, not a pass; so is exit 2 for a missing Stryker tool (the message gives the local install command): it is reported, not worked around. Other languages: the project's own tool.

## Rejection cases (the agents refer here)
- A fix test gives NOT RED, RED FOR ANOTHER REASON or AMBIGUOUS REASON.
- A "not verifiable" red is presented as verified.
- `verify` fails and the change is not the reviewer's.
- `assert-diff` lists something undeclared, or declared without a technical justification showing that the behavior is still covered.

## Commands
```
round_guard.py snapshot 4b1-r1
round_guard.py red-green --base 4b1-r1 --expect "STALE ENTRY KEPT" --workdir <existing temporary folder> \
    --scope software --cwd software --overlay software/tests/x/test_y.py \
    --report <temporary folder>/rg_B1.json -- uv run pytest tests/x/test_y.py::test_z -q
round_guard.py seal <attacks>/4b1-r1 [--reason "..." --accept file.py]
round_guard.py verify <attacks>/4b1-r1 --digest <sha256>
round_guard.py assert-diff --base 4b1-r1 --paths software/tests
```
- `--base` only accepts a snapshot (`refs/rounds/NAME`), never a branch with the same name. To compare against any commit, `--base-commit <commit>` is used, and the report says so.
- `--overlay` copies files from the current tree onto the old copy. Paths are relative to the repo root, and `..`, `:` or paths that leave the repo are not accepted.
- `--scope` limits what is extracted from the snapshot. If the test needs something outside the scope or ignored by git, it is added with `--overlay`; the `--expect` is never loosened.
- `--report` creates a new file outside the repo; it never overwrites an existing one.

## Caution: `red-green` runs the code with the bug
The old copy runs with the same environment as the session. If an environment variable points to a real folder (a data or evidence root), the old code can write there. Before running it, those variables must be removed or redirected.

## What `assert-diff` detects
It is conservative on purpose: **any change in test code that already existed is a finding to declare**. Only adding new tests comes out clean. When it can, it names the type:
- **Python** (with `ast`):
  - assertions removed or changed, including multi-line ones and tolerances;
  - decorators changed (parametrize, skip);
  - `return`, `raise` or `skip` before the first assertion;
  - deleted tests;
  - module-level or class-level code changed (constants, marks);
  - any other change in the body of an existing test, such as wrapping it in `try` or `if`, which comes out as "TEST CODE CHANGED";
  - in new code, even if it is a new file: a `conftest.py`, module-level code, a `pytest_*` hook, an `autouse` fixture and a fixture that takes the name of one that already existed.
- **JS/TS and C#**: each removed or changed line of an existing test file.
- **Always:** test files renamed, moved or deleted; non-code references changed (golden, data); and any change in the whole test configuration section: `[tool.pytest.*]` and the `pytest11` entries of `pyproject.toml`, `[pytest]` or `[tool:pytest]` of `pytest.ini`, `tox.ini` and `setup.cfg`, and the `jest`, `vitest` or `scripts.test` keys of `package.json`. The whole section is compared, without a list of "dangerous" keys.
- **Outside its scope:** thresholds that live outside the tests, such as `config/`. Those are reviewed with `git diff <snapshot> -- config/`.

## Honest limits
- **Red-green** proves that the test distinguishes the code from before from the code after, not that it covers everything. A test that only confirms a new name, with a specific `--expect`, can pass. That is why the reviewer reads the test and its mutants follow.
- **`assert-diff`** compares the code of the tests, not what their helpers do. There are three holes accepted as risk, because they require deliberate tricks:
  - a helper in another module that stops verifying something only appears if that module is under a tests folder;
  - it does not follow imports to modules outside the tests that patch something when imported;
  - it does not recognize state-changing calls written with dunder names (`mod.__setattr__(...)`).
- **New configuration file:** any of the list (for example `pytest.toml`, which pytest 9 reads natively) comes out as "TEST CONFIG ADDED", because it can change which one pytest uses.
- **`--expect` only searches in the lines where a Python runner reports the failure:**
  - the `E` lines of pytest;
  - what comes after " - " in the `FAILED` lines;
  - the exception lines (`XxxError: …`).

  The printed code, the captured output, the headers and the file names never count. That is why **red-green only works with Python runners** (pytest, unittest): Jest or dotnet put the detail indented and give "RED FOR ANOTHER REASON", which fails on the safe side. A test that deliberately prints a line shaped like an exception could fool it; the reviewer reads `old_tail`.
- **A nested repo** inside the tree makes the snapshot refuse, because it would save only a pointer. For already registered submodules the commit is saved, not the content.
- **The seal** detects changes, it does not prevent them. It covers errors of an agent, not someone who also changes the digest in the message.
