"""The SessionStart rounds reminder (`.claude/hooks/rounds_reminder.py`).

Guards:
  * a finished tracked agent without a row is listed; a logged one, an unfinished one and an untracked type are not;
  * agents that started before the tracking start are ignored;
  * approvals with an empty post-approval defect count are listed; 0 counts as checked;
  * nothing is printed when everything is logged, and bad input never fails the session (exit 0).
Hooks run as processes with the JSON on stdin, as Claude Code runs them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "hooks" / "rounds_reminder.py"
HEADER = (
    "fecha,etapa,ronda,rol,modelo,nivel,veredicto,bloqueantes,mayores,menores,"
    "rojo_verde,tokens,duracion_min,defectos_tras_aprobar,nota,agente\n"
)


def make_agent(
    sessions: Path, agent_id: str, agent_type: str, *, finished: bool = True, stamp: str = "2026-11-17T15:00:00Z"
) -> None:
    folder = sessions / "s1" / "subagents"
    folder.mkdir(parents=True, exist_ok=True)
    meta = {"agentType": agent_type, "description": f"task {agent_id}", "finished": finished}
    (folder / f"agent-{agent_id}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (folder / f"agent-{agent_id}.jsonl").write_text(json.dumps({"timestamp": stamp}) + "\n", encoding="utf-8")


def run(project: Path, sessions: Path, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    payload = stdin if stdin is not None else json.dumps({"transcript_path": str(sessions / "s1.jsonl")})
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(project)}
    return subprocess.run(
        [sys.executable, "-I", str(HOOK)],
        input=payload,
        text=True,
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )


def setup(tmp_path: Path, rows: str) -> tuple[Path, Path]:
    project, sessions = tmp_path / "proj", tmp_path / "sessions"
    (project / "contexto").mkdir(parents=True)
    sessions.mkdir()
    (project / "contexto" / "RONDAS.csv").write_text(HEADER + rows, encoding="utf-8")
    (project / ".claude").mkdir(parents=True, exist_ok=True)
    (project / ".claude" / "orion.json").write_text('{"rounds_log": "contexto/RONDAS.csv", "rounds_tracked_agents": ["scene-planner"]}', encoding="utf-8")
    return project, sessions


def test_lists_only_finished_tracked_unlogged_agents(tmp_path: Path) -> None:
    project, sessions = setup(tmp_path, "2026-11-16,a,0,worker,sonnet,medium,delivered,,,,,,,,,a00000001aa\n")
    make_agent(sessions, "a00000001aa", "software-engineer")  # logged
    make_agent(sessions, "a00000002bb", "architecture-reviewer")  # missing -> listed
    make_agent(sessions, "a00000003cc", "software-engineer", finished=False)  # still running
    make_agent(sessions, "a00000004dd", "source-collector")  # not a tracked type
    make_agent(sessions, "a00000005ee", "software-engineer", stamp="2026-11-10T15:00:00Z")  # before tracking start
    out = run(project, sessions)
    assert out.returncode == 0
    assert "a00000002bb" in out.stdout
    for absent in ("a00000001aa", "a00000003cc", "a00000004dd", "a00000005ee"):
        assert absent not in out.stdout
    assert "1 finished agent round(s)" in out.stdout


def test_lists_approvals_without_post_approval_count(tmp_path: Path) -> None:
    rows = (
        "2026-11-16,a,0,reviewer,opus,medium,approved with minor changes,0,0,2,,,,,,a0000000111\n"
        "2026-11-16,b,0,reviewer,opus,medium,aprobada con cambios menores,0,0,1,,,,0,,a0000000222\n"
        "2026-11-16,c,0,reviewer,opus,medium,rejected,1,0,0,,,,,,a0000000333\n"
    )
    project, sessions = setup(tmp_path, rows)
    out = run(project, sessions)
    assert out.returncode == 0
    assert "1 approval(s)" in out.stdout
    assert "2026-11-16 a 0 reviewer" in out.stdout
    assert " b 0 " not in out.stdout and " c 0 " not in out.stdout


def test_silent_when_everything_is_logged(tmp_path: Path) -> None:
    project, sessions = setup(tmp_path, "2026-11-16,a,0,reviewer,opus,medium,approved,0,0,0,,,,0,,a00000001aa\n")
    make_agent(sessions, "a00000001aa", "architecture-reviewer")
    out = run(project, sessions)
    assert out.returncode == 0 and out.stdout == ""


def test_text_in_the_agente_column_does_not_move_the_tracking_start(tmp_path: Path) -> None:
    rows = (
        "2026-11-13,old,r1,revisor,opus,medio,aprobada,0,0,0,,,,,nota con,coma suelta\n"
        "2026-11-16,a,0,reviewer,opus,medium,approved,0,0,0,,,,0,,a00000001aa\n"
    )
    project, sessions = setup(tmp_path, rows)
    make_agent(sessions, "a00000001aa", "architecture-reviewer")
    make_agent(sessions, "a00000002bb", "software-engineer", stamp="2026-11-14T15:00:00Z")  # before 11-16
    out = run(project, sessions)
    assert out.returncode == 0 and out.stdout == ""


def test_bad_input_never_fails_the_session(tmp_path: Path) -> None:
    project, sessions = setup(tmp_path, "")
    for stdin in ("not json", "{}", json.dumps({"transcript_path": str(tmp_path / "nowhere" / "x.jsonl")})):
        out = run(project, sessions, stdin)
        assert out.returncode == 0 and out.stdout == ""


def test_lists_new_rows_with_values_outside_the_fixed_sets(tmp_path: Path) -> None:
    """From 2026-11-21 rol, nivel and veredicto take fixed English values (orchestrate-stages, rounds log)."""
    rows = (
        "2026-11-21,a,0,worker,sonnet,medium,delivered,,,,,,,,,a00000001aa\n"
        "2026-11-21,a,0,revisor,sonnet,medio,aprobada,,,,,,,0,,a00000002aa\n"
        "2026-11-21,b,1,reviewer,opus,high,approved-with-minors,,,,,,,0,,a00000003aa\n"
        "2026-11-20,c,0,ingeniero,sonnet,alto,entregado,,,,,,,,,a00000004aa\n"
    )
    project, sessions = setup(tmp_path, rows)
    (project / ".claude" / "orion.json").write_text('{"rounds_log": "contexto/RONDAS.csv", "rounds_fixed_values_from": "2026-11-21"}', encoding="utf-8")
    out = run(project, sessions).stdout
    assert "Rounds log: 1 row(s) dated 2026-11-21 or later use values outside the fixed sets" in out
    assert "2026-11-21 a 0: rol 'revisor', nivel 'medio', veredicto 'aprobada'" in out
    assert " b 1" not in out and " c 0" not in out


def test_fixed_values_do_not_print_anything(tmp_path: Path) -> None:
    rows = "2026-11-21,a,0,reviewer,sonnet,low,approved,,,,,,,0,,a00000001aa\n"
    project, sessions = setup(tmp_path, rows)
    assert run(project, sessions).stdout == ""


# ---- Orion generalization (2026-11-21) ----

EN_HEADER = ("date,stage,round,role,model,level,verdict,blocking,major,minor,red_green,tokens,duration_min,"
             "defects_after_approval,note,agent\n")


def setup_en(tmp_path: Path, rows: str, rel: str = "ROUNDS.csv") -> tuple[Path, Path]:
    project, sessions = tmp_path / "proj", tmp_path / "sessions"
    (project / rel).parent.mkdir(parents=True, exist_ok=True)
    (project / rel).write_text(EN_HEADER + rows, encoding="utf-8")
    sessions.mkdir(parents=True, exist_ok=True)
    return project, sessions


def test_english_log_at_root_and_namespaced_agent(tmp_path: Path) -> None:
    rows = "2026-11-17,s,1,reviewer,sonnet,medium,approved,,,,,,,,,a00000001aa\n"
    project, sessions = setup_en(tmp_path, rows)
    make_agent(sessions, "a00000009ff", "orion:software-engineer")
    out = run(project, sessions).stdout
    assert "a00000009ff orion:software-engineer" in out
    assert "1 approval(s) with defects_after_approval empty" in out
    assert "2026-11-17 s 1 reviewer" in out


def test_english_log_in_docs_folder_is_found(tmp_path: Path) -> None:
    rows = "2026-11-17,s,1,reviewer,sonnet,medium,approved,,,,,,,0,,a00000001aa\n"
    project, sessions = setup_en(tmp_path, rows, rel="docs/ROUNDS.csv")
    make_agent(sessions, "a00000009ff", "software-engineer")
    assert "a00000009ff" in run(project, sessions).stdout


def test_no_log_is_silent(tmp_path: Path) -> None:
    project, sessions = tmp_path / "proj", tmp_path / "sessions"
    project.mkdir(); sessions.mkdir()
    make_agent(sessions, "a00000009ff", "software-engineer")
    out = run(project, sessions)
    assert out.returncode == 0 and out.stdout == ""


def test_off_values_use_the_logs_own_column_names(tmp_path: Path) -> None:
    rows = ("2026-11-21,a,0,worker,sonnet,medium,delivered,,,,,,,,,a00000001aa\n"
            "2026-11-22,b,0,revisor,sonnet,medio,ok,,,,,,,0,,a00000002aa\n")
    project, sessions = setup_en(tmp_path, rows)
    out = run(project, sessions).stdout
    assert "2026-11-22 b 0: role 'revisor', level 'medio', verdict 'ok'" in out
