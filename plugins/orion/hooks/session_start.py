"""SessionStart: inject the short, always-on core of the orion process.

Plugins cannot ship rules (CLAUDE.md), so the few facts that must never be forgotten are injected here as
additionalContext; the detail lives in skills that load on demand. Keep this text short: it costs tokens on
every request. Phrased as facts, per the hooks docs (imperative "system" phrasing can trip injection defenses).
"""
import json
import sys

CORE = """The orion plugin is active in this project. Its process for product code:
- Every change to product code gets a risk level first (skill orion:risk-levels). High: changed logic that deletes, moves or protects existing data or evidence; secrets or authentication; persistence that writes, migrates or deletes existing data, caches and their keys, concurrency (even in new code); spending; publishing. Medium: any other behavior change, including new code with no users. Low: docs, comments, names, new tests only.
- Medium and High changes are built by a orion:software-engineer worker and reviewed by an independent orion:architecture-reviewer before the stage is approved (skill orion:orchestrate-stages). Low changes are done directly with the area's tests.
- Fixes of blocking or major findings follow skill orion:correction-round (snapshot, red-green, sealed attacks).
- Code or data that touches files, paths or external input starts with a threat table (skill orion:threat-analysis).
- Medium or High work starts with a plan agreed with the user (skill orion:clarify-plan, asked in the main conversation).
- A new feature, rule or design at Medium or High starts with a References note before code (skill orion:research: context7 only for library docs, the web only from its curated list).
- Tests: a worker runs only its new tests and the touched area's fast tests; the orchestrator runs the full suite once per batch and every heavy run, one at a time; a brief never asks a worker or reviewer for the full suite, a slow tier or hand-made mutants (skill orion:risk-levels, Which tests to run).
- A hook enforces task splitting: a software-engineer launch needs a "Task: N of M" or "Task: single, estimate: <F> files, <M> min, reason: ..." line."""


def main():
    try:
        json.load(sys.stdin)
    except Exception:
        pass
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": CORE}}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
