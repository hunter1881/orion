"""SessionStart: inject the short, always-on core of the orion process.

Plugins cannot ship rules (CLAUDE.md), so the few facts that must never be forgotten are injected here as
additionalContext; the detail lives in skills that load on demand. Keep this text short: it costs tokens on
every request. Phrased as facts, per the hooks docs (imperative "system" phrasing can trip injection defenses).
"""
import json
import sys

CORE = """The orion plugin is active. For any change to product code:
- Set a risk level first (skill orion:risk-levels). High: logic that deletes, moves or protects existing data; secrets or authentication; persistence that changes existing data, caches, concurrency; spending; publishing. Medium: any other behavior change. Low: docs, names, new tests only.
- Medium and High: plan with the user first (skill orion:clarify-plan), research a new design (skill orion:research), build with orion:software-engineer, review with orion:architecture-reviewer (skill orion:orchestrate-stages); fixes follow skill orion:correction-round.
- Every worker and reviewer brief carries "Risk: <level> (trigger: ...)" and "Tests: <scope>"; a worker brief also carries "Task: N of M" or "Task: single, estimate: <F> files, <M> min, reason: ...". A hook refuses a brief without them, or one whose Tests line asks for the full suite, a project heavy test or hand-made mutants (for those three only, the escape is a line "Tests-override: <reason>"; missing lines have no escape).
- Workers run only their new tests and the touched area; the orchestrator runs the full suite once per batch and every heavy run, one at a time."""


def main():
    try:
        json.load(sys.stdin)
    except Exception:
        pass
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": CORE}}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
