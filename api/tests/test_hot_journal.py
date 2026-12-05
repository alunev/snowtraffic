"""A poller killed mid-write leaves a hot journal next to traffic.db. The API opens the
database read-only, and a read-only connection cannot roll a hot journal back, so every
data endpoint used to answer a bare 500 until a poller next saved a row; if Google or
SNOTEL was failing too, the pollers never opened the database and the outage lasted.

Now the API answers a JSON 503 with Retry-After while the journal is there, and each
poller opens the database read-write at the start of every run, before it fetches
anything, which rolls the journal back. The journal here is real: a child process starts
a write, spills pages to disk and SIGKILLs itself."""
import importlib
import signal
import sqlite3
import subprocess
import sys
import types
from datetime import datetime
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient

import main
from tests import seeded

POLLER = Path(__file__).resolve().parents[2] / "poller"

KILLED_WRITER = r"""
import os, signal, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA cache_size=1")  # a tiny cache: dirty pages spill to the file mid-write
conn.execute("BEGIN")
conn.executemany("INSERT INTO weather_data (station_id, station_name) VALUES ('x', ?)",
                 [("y" * 500,) for _ in range(2000)])
conn.execute("DELETE FROM travel_times")
os.kill(os.getpid(), signal.SIGKILL)
"""

ENDPOINTS = ["/routes", "/current", "/current/redmond-stevens-eb",
             "/history/redmond-stevens-eb", "/segments/redmond-stevens-eb",
             "/weather/current", "/weather/history", "/weather/snotel-791"]


@pytest.fixture
def hot_db(tmp_path, monkeypatch):
    db = tmp_path / "traffic.db"
    seeded.build(db, datetime.now(), days=2)
    killed = subprocess.run([sys.executable, "-c", KILLED_WRITER, str(db)], timeout=60)
    assert killed.returncode == -signal.SIGKILL
    # The plant worked: the journal is there, and a read-only open cannot read past it.
    assert (tmp_path / "traffic.db-journal").stat().st_size > 0
    with pytest.raises(sqlite3.OperationalError):
        sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True).execute(
            "SELECT COUNT(*) FROM travel_times").fetchone()
    monkeypatch.setattr(main, "DB_PATH", db)
    return db


@pytest.fixture
def api():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.mark.parametrize("path", ENDPOINTS)
def test_api_answers_json_503_while_the_journal_is_hot(hot_db, api, path):
    r = api.get(path)
    assert r.status_code == 503, r.text
    assert r.json() == {"detail": "Database temporarily unavailable"}
    assert r.headers["retry-after"] == "60"



def test_the_503_logs_the_database_error(hot_db, api, caplog):
    """A bad query is an sqlite3.Error too: the public answer hides the text, the server
    log keeps it, so a real bug behind a 503 is still seen."""
    with caplog.at_level("ERROR", logger="uvicorn.error"):
        assert api.get("/routes").status_code == 503
    logged = [r.getMessage() for r in caplog.records if r.name == "uvicorn.error"]
    assert len(logged) == 1 and "/routes" in logged[0] and "OperationalError" in logged[0], logged

def load_poller(name, monkeypatch, config):
    monkeypatch.setitem(sys.modules, "config", types.SimpleNamespace(**config))
    monkeypatch.syspath_prepend(str(POLLER))
    monkeypatch.delitem(sys.modules, name, raising=False)
    return importlib.import_module(name)


def refused(*args, **kwargs):
    raise requests.exceptions.ConnectionError("upstream is down too")


def run_weather_poller(db, monkeypatch):
    module = load_poller("poll_weather", monkeypatch, {
        "DB_PATH": db, "AWDB_API_URL": "http://test.invalid", "WEATHER_STATIONS": [
            {"id": "snotel-791", "name": "SNOTEL 791", "triplet": "791:WA:SNTL",
             "elevation": 3940, "type": "base"}]})
    monkeypatch.setattr(module.requests, "get", refused)
    module.main()


def run_gmaps_poller(db, monkeypatch):
    module = load_poller("poll_gmaps", monkeypatch, {
        "GOOGLE_MAPS_API_KEY": "fake-key", "DB_PATH": db,
        "ROUTES": [{"id": "r", "name": "R", "origin": "A", "destination": "B"}],
        "ARCHIVED_ROUTES": []})
    monkeypatch.setattr(module.requests, "post", refused)
    module.main()


@pytest.mark.parametrize("run_poller", [run_weather_poller, run_gmaps_poller])
def test_a_poller_run_that_fetches_nothing_still_clears_the_journal(
        hot_db, api, run_poller, monkeypatch):
    run_poller(hot_db, monkeypatch)
    journal = hot_db.parent / "traffic.db-journal"
    assert not journal.exists() or journal.stat().st_size == 0
    for path in ENDPOINTS:
        r = api.get(path)
        assert r.status_code == 200, (path, r.status_code)
    # The killed write is rolled back: its 2000 rows never appear, the deleted rows are back.
    ro = sqlite3.connect(f"{hot_db.as_uri()}?mode=ro", uri=True)
    assert ro.execute("SELECT COUNT(*) FROM weather_data WHERE station_id = 'x'").fetchone() == (0,)
    assert ro.execute("SELECT COUNT(*) FROM travel_times").fetchone()[0] > 0
