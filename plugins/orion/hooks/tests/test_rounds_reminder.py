"""The SessionStart rounds reminder (hooks/rounds_reminder.py).

Guards:
  * a finished tracked agent without a row is listed; a logged one, an unfinished one and an untracked type are not;
  * agents that started before the tracking start are ignored; namespaced agent types count;
  * approvals with an empty defects_after_approval are listed; 0 counts as checked; works without agent ids;
  * values outside the fixed sets are listed; non-ISO dates are reported and do not silence the other checks;
  * log location and extra tracked agents come from .claude/orion.json; bad settings fall back to defaults;
  * nothing is printed when everything is logged, and bad input never fails the session (exit 0, no stderr).
Hooks run as processes with the JSON on stdin, as Claude Code runs them.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "rounds_reminder.py"
HEADER = ("date,stage,round,role,model,level,verdict,blocking,major,minor,red_green,tokens,duration_min,"
          "defects_after_approval,note,agent\n")


def make_agent(sessions, agent_id, agent_type, *, finished=True, stamp="2026-11-17T15:00:00Z"):
    folder = sessions / "s1" / "subagents"
    folder.mkdir(parents=True, exist_ok=True)
    meta = {"agentType": agent_type, "description": f"task {agent_id}", "finished": finished}
    (folder / f"agent-{agent_id}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (folder / f"agent-{agent_id}.jsonl").write_text(json.dumps({"timestamp": stamp}) + "\n", encoding="utf-8")


def run(project, sessions, stdin=None):
    payload = stdin if stdin is not None else json.dumps({"transcript_path": str(sessions / "s1.jsonl")})
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(project)}
    return subprocess.run([sys.executable, "-I", str(HOOK)], input=payload, capture_output=True, text=True,
                          env=env, timeout=30)


def setup(tmp_path, rows, rel="ROUNDS.csv", header=HEADER):
    project, sessions = tmp_path / "proj", tmp_path / "sessions"
    (project / rel).parent.mkdir(parents=True, exist_ok=True)
    (project / rel).write_text(header + rows, encoding="utf-8")
    sessions.mkdir(parents=True, exist_ok=True)
    return project, sessions


def settings(project, data):
    (project / ".claude").mkdir(exist_ok=True)
    (project / ".claude" / "orion.json").write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


ROW = "2026-11-16,a,0,worker,sonnet,medium,delivered,,,,,,,,,a00000001aa\n"


def test_lists_finished_tracked_agents_without_a_row(tmp_path):
    project, sessions = setup(tmp_path, ROW)
    make_agent(sessions, "a00000001aa", "software-engineer")
    make_agent(sessions, "a00000002bb", "architecture-reviewer")
    make_agent(sessions, "a00000003cc", "orion:software-engineer")
    make_agent(sessions, "a00000004dd", "software-engineer", finished=False)
    make_agent(sessions, "a00000005ee", "Explore")
    out = run(project, sessions).stdout
    assert "2 finished agent round(s) have no row in ROUNDS.csv" in out
    assert "a00000002bb" in out and "a00000003cc" in out
    assert "a00000001aa" not in out and "a00000004dd" not in out and "a00000005ee" not in out


def test_agents_before_the_tracking_start_are_ignored(tmp_path):
    project, sessions = setup(tmp_path, ROW)
    make_agent(sessions, "a00000002bb", "software-engineer", stamp="2026-11-14T15:00:00Z")
    assert run(project, sessions).stdout == ""


def test_unchecked_approvals_are_listed_and_zero_counts_as_checked(tmp_path):
    rows = ("2026-11-16,a,0,reviewer,opus,high,approved,,,,,,,,,a0000000111\n"
            "2026-11-16,b,0,reviewer,opus,medium,approved-with-minors,0,0,1,,,,0,,a0000000222\n"
            "2026-11-17,c,1,reviewer,sonnet,medium,rejected,0,1,0,,,,,,a0000000333\n")
    project, sessions = setup(tmp_path, rows)
    out = run(project, sessions).stdout
    assert "1 approval(s) with defects_after_approval empty" in out
    assert "2026-11-16 a 0 reviewer" in out and " b 0" not in out and " c 1" not in out


def test_log_without_agent_ids_still_reminds_unchecked_approvals(tmp_path):
    project, sessions = setup(tmp_path, "2026-11-21,s,1,reviewer,sonnet,high,approved,,,,,,,,,\n")
    assert "1 approval(s) with defects_after_approval empty" in run(project, sessions).stdout


def test_values_outside_the_fixed_sets_are_listed(tmp_path):
    rows = ("2026-11-21,a,0,worker,sonnet,medium,delivered,,,,,,,,,a00000001aa\n"
            "2026-11-21,b,0,checker,sonnet,mid,ok,,,,,,,0,,a00000002aa\n")
    project, sessions = setup(tmp_path, rows)
    out = run(project, sessions).stdout
    assert "1 row(s) use values outside the fixed sets" in out
    assert "2026-11-21 b 0: role 'checker', level 'mid', verdict 'ok'" in out and " a 0:" not in out


def test_rows_waiting_for_labels_are_not_invalid_and_are_listed_once_with_their_ids(tmp_path):
    rows = ("2026-11-21,a,,worker,sonnet,,,,,,,,,,,a00000001aa\n"
            "2026-11-21,b,,reviewer,sonnet,,,,,,,,,,,a00000002aa\n"
            "2026-11-21,c,1,reviewer,sonnet,high,approved,,,,,,,0,,a00000003aa\n")
    project, sessions = setup(tmp_path, rows)
    out = run(project, sessions).stdout
    assert "outside the fixed sets" not in out
    assert out.count("still wait for their labels") == 1 and "2 row(s)" in out
    assert "a00000001aa, a00000002aa" in out and "a00000003aa" not in out
    assert "orion-round <agent-id> --stage" in out


def test_real_invalid_values_are_still_reported_next_to_waiting_rows(tmp_path):
    rows = ("2026-11-21,a,,worker,sonnet,,,,,,,,,,,a00000001aa\n"
            "2026-11-21,b,0,checker,sonnet,mid,ok,,,,,,,0,,a00000002aa\n"
            "2026-11-21,c,0,worker,sonnet,,ok,,,,,,,0,,a00000003aa\n")
    project, sessions = setup(tmp_path, rows)
    out = run(project, sessions).stdout
    assert "2 row(s) use values outside the fixed sets" in out
    assert "b 0: role 'checker', level 'mid', verdict 'ok'" in out and "c 0: verdict 'ok'" in out and " a :" not in out


def test_reminder_never_tells_the_user_to_write_rows_by_hand(tmp_path):
    rows = "2026-11-21,s,1,reviewer,sonnet,high,approved,,,,,,,,,a00000001aa\n"
    project, sessions = setup(tmp_path, rows)
    make_agent(sessions, "a00000002aa", "orion:software-engineer", stamp="2026-11-22T10:00:00Z")
    out = run(project, sessions).stdout
    assert "add one per round" not in out and "add it to that approval row" not in out
    assert "`orion-round` only edits rows that exist" in out and "check that Python 3.11+ is on PATH" in out
    assert "orion-round --set-defects <agent-id> N" in out


def test_empty_values_that_are_not_waiting_labels_are_still_invalid(tmp_path):
    """Empty level/verdict only count as waiting on a hook row (agent id); empty role and hand rows stay invalid."""
    rows = ("2026-11-21,hand-verdict,1,reviewer,sonnet,high,,,,,,,,0,,\n"
            "2026-11-21,hand-level,1,reviewer,sonnet,,approved,,,,,,,0,,\n"
            "2026-11-21,hand-role,1,,sonnet,high,approved,,,,,,,0,,\n"
            "2026-11-21,hook-role,1,,sonnet,high,approved,,,,,,,0,,a00000004aa\n"
            "2026-11-21,hook-waiting,,worker,sonnet,,,,,,,,,,,a00000005aa\n")
    project, sessions = setup(tmp_path, rows)
    out = run(project, sessions).stdout
    assert "4 row(s) use values outside the fixed sets" in out
    for stage, bad in (("hand-verdict", "verdict ''"), ("hand-level", "level ''"), ("hand-role", "role ''"),
                       ("hook-role", "role ''")):
        assert f"{stage} 1: {bad}" in out, stage
    assert "hook-waiting" not in out and "1 row(s) in ROUNDS.csv still wait for their labels" in out


def test_non_iso_date_is_reported_and_does_not_silence_the_rest(tmp_path):
    rows = ("2026-11-17,s,1,reviewer,sonnet,medium,approved,,,,,,,,,a00000001aa\n"
            "21/11/2026,t,1,reviewer,sonnet,medium,approved,,,,,,,,,a00000002aa\n")
    project, sessions = setup(tmp_path, rows)
    out = run(project, sessions).stdout
    assert "1 approval(s)" in out and "is not YYYY-MM-DD" in out and "21/11/2026 t 1" in out


def test_unquoted_comma_in_a_note_does_not_break_the_hook(tmp_path):
    rows = "2026-11-13,old,r1,reviewer,opus,medium,approved,0,0,0,,,,0,note with,stray comma\n"
    project, sessions = setup(tmp_path, rows)
    out = run(project, sessions)
    assert out.returncode == 0 and out.stderr == ""


def test_everything_logged_prints_nothing(tmp_path):
    project, sessions = setup(tmp_path, "2026-11-16,a,0,reviewer,opus,medium,approved,0,0,0,,,,0,,a00000001aa\n")
    make_agent(sessions, "a00000001aa", "architecture-reviewer")
    assert run(project, sessions).stdout == ""


def test_default_log_locations(tmp_path):
    for rel in ("ROUNDS.csv", "docs/ROUNDS.csv"):
        project, sessions = setup(tmp_path / rel.replace("/", "_"), "2026-11-17,s,1,reviewer,sonnet,medium,approved,,,,,,,,,a1b2c3d4e5\n", rel=rel)
        assert "1 approval(s)" in run(project, sessions).stdout


def test_other_log_location_needs_settings(tmp_path):
    project, sessions = setup(tmp_path, "2026-11-17,s,1,reviewer,sonnet,medium,approved,,,,,,,,,a1b2c3d4e5\n", rel="logs/rounds.csv")
    assert run(project, sessions).stdout == ""
    settings(project, {"rounds_log": "logs/rounds.csv"})
    assert "1 approval(s)" in run(project, sessions).stdout


def test_extra_tracked_agents_come_from_settings(tmp_path):
    project, sessions = setup(tmp_path, "2026-11-17,s,1,reviewer,sonnet,medium,approved,,,,,,,0,,a00000001aa\n")
    make_agent(sessions, "a00000007ee", "docs-writer")
    assert "a00000007ee" not in run(project, sessions).stdout
    settings(project, {"rounds_tracked_agents": ["docs-writer"]})
    assert "a00000007ee" in run(project, sessions).stdout


def test_bad_settings_fall_back_to_defaults(tmp_path):
    project, sessions = setup(tmp_path, "2026-11-17,s,1,reviewer,sonnet,medium,approved,,,,,,,,,a1b2c3d4e5\n")
    for bad in ("{bad", "5", "[]", '{"rounds_tracked_agents": "x"}'):
        settings(project, bad)
        out = run(project, sessions)
        assert out.returncode == 0 and "1 approval(s)" in out.stdout


def test_no_log_is_silent(tmp_path):
    project, sessions = tmp_path / "proj", tmp_path / "sessions"
    project.mkdir()
    sessions.mkdir()
    make_agent(sessions, "a00000009ff", "software-engineer")
    out = run(project, sessions)
    assert out.returncode == 0 and out.stdout == ""


def test_bad_input_never_fails_the_session(tmp_path):
    project, sessions = setup(tmp_path, "")
    for stdin in ("not json", "{}", json.dumps({"transcript_path": str(tmp_path / "nowhere" / "x.jsonl")})):
        out = run(project, sessions, stdin)
        assert out.returncode == 0 and out.stdout == "" and out.stderr == ""


def test_non_ascii_text_never_prints_an_error(tmp_path):
    project, sessions = setup(tmp_path, "2026-11-21,stage→ü\U0001F600,1,reviewer,sonnet,high,approved,,,,,,,,,\n")
    out = run(project, sessions)
    assert out.returncode == 0 and out.stderr == "" and "1 approval(s)" in out.stdout


def test_session_start_wiring_has_a_timeout():
    hooks = json.loads((HOOK.parent / "hooks.json").read_text(encoding="utf-8"))
    cmds = [h for g in hooks["hooks"]["SessionStart"] for h in g["hooks"] if "rounds_reminder" in h["command"]]
    assert cmds and all(h.get("timeout") for h in cmds)
