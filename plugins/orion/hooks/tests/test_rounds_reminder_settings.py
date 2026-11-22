"""Settings-driven behavior of rounds_reminder.py: log location and extra tracked agents (.claude/orion.json)."""
from pathlib import Path

from test_rounds_reminder import HEADER, make_agent, run, setup_en

ROW = "2026-11-17,s,1,reviewer,sonnet,medium,approved,,,,,,,,,a00000001aa\n"


def test_default_log_locations_need_no_settings(tmp_path: Path) -> None:
    for rel in ("ROUNDS.csv", "docs/ROUNDS.csv"):
        project, sessions = setup_en(tmp_path / rel.replace("/", "_"), ROW, rel=rel)
        assert "1 approval(s)" in run(project, sessions).stdout


def test_other_log_location_is_ignored_without_settings(tmp_path: Path) -> None:
    project, sessions = tmp_path / "proj", tmp_path / "sessions"
    (project / "contexto").mkdir(parents=True)
    sessions.mkdir()
    (project / "contexto" / "RONDAS.csv").write_text(
        HEADER + "2026-11-17,s,1,revisor,opus,alto,aprobada,,,,,,,,,a00000001aa\n", encoding="utf-8")
    assert run(project, sessions).stdout == ""


def test_configured_log_location_is_used(tmp_path: Path) -> None:
    project, sessions = tmp_path / "proj", tmp_path / "sessions"
    (project / "logs").mkdir(parents=True)
    (project / ".claude").mkdir()
    sessions.mkdir()
    (project / "logs" / "rounds.csv").write_text(HEADER + "2026-11-17,s,1,revisor,opus,alto,aprobada,,,,,,,,,a00000001aa\n",
                                                encoding="utf-8")
    (project / ".claude" / "orion.json").write_text('{"rounds_log": "logs/rounds.csv"}', encoding="utf-8")
    assert "1 approval(s) with defectos_tras_aprobar empty" in run(project, sessions).stdout


def test_extra_tracked_agents_come_from_settings(tmp_path: Path) -> None:
    project, sessions = setup_en(tmp_path, "2026-11-17,s,1,reviewer,sonnet,medium,approved,,,,,,,0,,a00000001aa\n")
    make_agent(sessions, "a00000007ee", "scene-planner")
    assert "a00000007ee" not in run(project, sessions).stdout
    (project / ".claude").mkdir(exist_ok=True)
    (project / ".claude" / "orion.json").write_text('{"rounds_tracked_agents": ["scene-planner"]}', encoding="utf-8")
    assert "a00000007ee" in run(project, sessions).stdout


def test_bad_settings_fall_back_to_defaults(tmp_path: Path) -> None:
    project, sessions = setup_en(tmp_path, ROW)
    (project / ".claude").mkdir(exist_ok=True)
    for bad in ("{bad", "5", "[]", '{"rounds_log": 7, "rounds_tracked_agents": "x"}'):
        (project / ".claude" / "orion.json").write_text(bad, encoding="utf-8")
        out = run(project, sessions)
        assert out.returncode == 0 and "1 approval(s)" in out.stdout
