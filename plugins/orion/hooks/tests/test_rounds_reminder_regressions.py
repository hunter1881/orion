"""One regression test per finding of the 2026-11-21 review of the generalized rounds_reminder.py."""
from pathlib import Path

from test_rounds_reminder import make_agent, run, setup, setup_en


def test_f1_real_log_shape_without_settings_prints_no_off_values(tmp_path: Path) -> None:
    """An early row that happens to be clean must not start the fixed-values check."""
    rows = ("2026-11-16,a,0,reviewer,opus,high,approved,,,,,,,0,,a00000001aa\n"
            "2026-11-17,b,0,ingeniero,sonnet,alto,entregado,,,,,,,,,a00000002aa\n"
            "2026-11-18,c,1,revisor,opus,alto,rechazada,,,,,,,,,a00000003aa\n")
    project, sessions = setup(tmp_path, rows)
    assert "fixed sets" not in run(project, sessions).stdout


def test_f2_mixed_language_columns_take_the_non_empty_value(tmp_path: Path) -> None:
    project, sessions = tmp_path / "proj", tmp_path / "sessions"
    project.mkdir()
    sessions.mkdir()
    (project / "ROUNDS.csv").write_text("fecha,date,etapa,ronda,rol,veredicto,defectos_tras_aprobar,agent\n"
                                        ",2026-11-17,s,1,reviewer,approved,,a00000001aa\n", encoding="utf-8")
    make_agent(sessions, "a00000009ff", "software-engineer")
    out = run(project, sessions).stdout
    assert "a00000009ff" in out and "1 approval(s)" in out


def test_f3_non_iso_date_is_reported_and_does_not_silence_the_rest(tmp_path: Path) -> None:
    rows = ("2026-11-17,s,1,reviewer,sonnet,medium,approved,,,,,,,,,a00000001aa\n"
            "21/11/2026,t,1,reviewer,sonnet,medium,approved,,,,,,,,,a00000002aa\n")
    project, sessions = setup_en(tmp_path, rows)
    out = run(project, sessions).stdout
    assert "1 approval(s)" in out and "is not YYYY-MM-DD" in out and "21/11/2026 t 1" in out


def test_f4_log_without_agent_ids_still_reminds_unchecked_approvals(tmp_path: Path) -> None:
    rows = "2026-11-21,s,1,reviewer,sonnet,high,approved,,,,,,,,,\n"
    project, sessions = setup_en(tmp_path, rows)
    assert "1 approval(s) with defects_after_approval empty" in run(project, sessions).stdout


def test_f5_non_ascii_text_never_prints_an_error(tmp_path: Path) -> None:
    rows = "2026-11-21,etapa→ñ\U0001F600,1,reviewer,sonnet,high,approved,,,,,,,,,\n"
    project, sessions = setup_en(tmp_path, rows)
    out = run(project, sessions)
    assert out.returncode == 0 and out.stderr == "" and "1 approval(s)" in out.stdout


def test_f6_session_start_wiring_has_a_timeout() -> None:
    import json
    hooks = json.loads((Path(__file__).resolve().parents[1] / "hooks.json").read_text(encoding="utf-8"))
    cmds = [h for g in hooks["hooks"]["SessionStart"] for h in g["hooks"] if "rounds_reminder" in h["command"]]
    assert cmds and all(h.get("timeout") for h in cmds)
