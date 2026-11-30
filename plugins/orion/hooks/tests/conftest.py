"""Shared test setup for the hooks tests.

The orion-run and orion-mutate command lines take a machine-wide heavy-run lock in the user's profile. A test that starts
either CLI with the inherited environment would take the REAL lock and wait (up to an hour) whenever another heavy run
holds it. Every test in this folder therefore points ORION_HEAVY_LOCK to its own temporary file and drops
ORION_HEAVY_LOCK_HELD; subprocesses inherit os.environ, so the CLIs they start use the isolated lock too.
"""
import pytest

LOCK_ENV = 'ORION_HEAVY_LOCK'
HELD_ENV = 'ORION_HEAVY_LOCK_HELD'
HOME_ENV = 'ORION_RUN_HOME'


@pytest.fixture(autouse=True)
def isolated_heavy_lock(monkeypatch, tmp_path_factory):
    """A private heavy-run lock per test, never the user's real one."""
    lock = tmp_path_factory.mktemp('heavy-lock') / 'heavy-run.lock'
    monkeypatch.setenv(LOCK_ENV, str(lock))
    monkeypatch.delenv(HELD_ENV, raising=False)
    return lock


@pytest.fixture(autouse=True)
def isolated_run_home(monkeypatch, tmp_path_factory):
    """An empty private home for orion-run's settings and telemetry."""
    home = tmp_path_factory.mktemp('run-home')
    monkeypatch.setenv(HOME_ENV, str(home))
    return home


@pytest.fixture(autouse=True)
def no_inherited_pytest_settings(monkeypatch):
    """The suite itself runs under orion-run, which in slots mode caps xdist through PYTEST_XDIST_AUTO_NUM_WORKERS; a
    test that starts orion-run must not inherit that cap (or a caller's PYTEST_ADDOPTS) as if a user had set it."""
    monkeypatch.delenv('PYTEST_XDIST_AUTO_NUM_WORKERS', raising=False)
    monkeypatch.delenv('PYTEST_ADDOPTS', raising=False)
