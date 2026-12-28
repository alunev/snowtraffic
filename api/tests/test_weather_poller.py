"""poller/poll_weather.py: a malformed SNOTEL reading is skipped, never inserted.
One such row used to make /weather/* return 500
until someone edited the database.

Every run also writes data/stamp-weather.json, saying when it ran and how the snow source
answered, so /health can tell an upstream outage from a dead poller. No test here reaches the
network: requests.get is replaced for every test, and an unplanned call fails it.

poll_weather imports config, which loads .env; a stub config stands in for it, so
this test process never reads a real key."""
import importlib
import json
import sqlite3
import stat
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient

import main
from tests import seeded

POLLER = Path(__file__).resolve().parents[2] / "poller"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "traffic.db"
    conn = sqlite3.connect(path)
    conn.executescript(seeded.SCHEMA)
    conn.close()
    return path


STATION = {"id": "snotel-791", "name": "SNOTEL 791 - Stevens Pass", "triplet": "791:WA:SNTL",
           "elevation": 3940, "type": "base"}


class Upstream:
    """Stands in for requests.get: answers from `self.answer`, counts the calls."""

    def __init__(self):
        self.calls = 0
        self.answer = AssertionError("an unplanned request.get: no test may reach USDA")

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


class Response:
    def __init__(self, status_code, body=None, bad_json=False):
        self.status_code = status_code
        self.body = body
        self.bad_json = bad_json

    def json(self):
        if self.bad_json:
            raise requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0)
        return self.body


# The shape of a real AWDB answer, cut to one element
SNOTEL_OK = [{"stationTriplet": "791:WA:SNTL", "data": [
    {"stationElement": {"elementCode": "SNWD"},
     "values": [{"date": "2026-11-20 21:00", "value": 40.0},
                {"date": "2026-11-20 22:00", "value": 41.0}]}]}]


@pytest.fixture
def upstream():
    return Upstream()


@pytest.fixture
def poller(db, upstream, monkeypatch):
    stub = types.SimpleNamespace(DB_PATH=db, AWDB_API_URL="http://test.invalid",
                                 WEATHER_STATIONS=[STATION])
    monkeypatch.setitem(sys.modules, "config", stub)
    monkeypatch.syspath_prepend(str(POLLER))
    monkeypatch.delitem(sys.modules, "poll_weather", raising=False)
    module = importlib.import_module("poll_weather")
    monkeypatch.setattr(module.requests, "get", upstream.get)
    return module


# SNOTEL's measured_at is station time, UTC-8 all year. The endpoints read a window measured
# back from now (history?hours=720 is 30 days), so a reading that must show up in them is
# dated from today, not from a fixed day that ages out of the window.
STATION_TZ = timezone(timedelta(hours=-8))


def station_day(days_ago):
    """The station's calendar date `days_ago` days back from now, as 'YYYY-MM-DD'."""
    return (datetime.now(STATION_TZ) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def an_hour_ago():
    """An hour back on the station clock, rounded down to the hour (1-2 h old), in the
    'YYYY-MM-DD HH:MM' shape SNOTEL sends."""
    return (datetime.now(STATION_TZ) - timedelta(hours=1)).strftime("%Y-%m-%d %H:00")


def reading(**kw):
    r = {"station_id": "snotel-791", "station_name": "SNOTEL 791 - Stevens Pass",
         "station_elevation": 3940, "station_type": "base", "temperature_f": 28.4,
         "snow_depth_inches": 41.0, "total_precip_inches": 20.3, "measured_at": an_hour_ago()}
    r.update(kw)
    return r


GOOD = [
    reading(),
    reading(temperature_f=None, total_precip_inches=None),  # 282 live rows look like this
    reading(snow_depth_inches=0, temperature_f=-3),
    reading(measured_at="2026-01-04"),  # date-only, as 3 live rows are
]

BAD = {
    "no values at all": reading(temperature_f=None, snow_depth_inches=None,
                                total_precip_inches=None, measured_at=None),
    "measured_at missing": reading(measured_at=None),
    "measured_at empty": reading(measured_at=""),
    "measured_at garbage": reading(measured_at="yesterday-ish"),
    "measured_at compact date": reading(measured_at="20261110"),  # SQLite would store an integer
    "measured_at compact date and time": reading(measured_at="20261110T2200"),
    "measured_at impossible date": reading(measured_at="2026-13-45"),
    "measured_at not a string": reading(measured_at=20261110),
    "all values empty": reading(temperature_f=None, snow_depth_inches=None, total_precip_inches=None),
    "value is text": reading(snow_depth_inches="abc"),
    "value is empty text": reading(temperature_f=""),
    "value is numeric text": reading(total_precip_inches="20.3"),
    "value is bool": reading(snow_depth_inches=True),
    "value is NaN": reading(temperature_f=float("nan")),
    "value is inf": reading(snow_depth_inches=float("inf")),
}


def rows(db):
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT measured_at, temperature_f, snow_depth_inches,"
                            " total_precip_inches FROM weather_data").fetchall()


@pytest.mark.parametrize("good", GOOD)
def test_good_reading_is_saved(poller, db, good):
    poller.save_to_database(good)
    assert rows(db) == [(good["measured_at"], good["temperature_f"],
                         good["snow_depth_inches"], good["total_precip_inches"])]


@pytest.mark.parametrize("bad", BAD.values(), ids=BAD.keys())
def test_malformed_reading_is_skipped(poller, db, bad):
    poller.save_to_database(bad)
    assert rows(db) == []


@pytest.mark.parametrize("bad", BAD.values(), ids=BAD.keys())
def test_weather_endpoints_survive_after_a_malformed_poll(poller, db, bad, monkeypatch):
    """End to end: a good poll, then the malformed one, then every weather endpoint."""
    poller.save_to_database(reading())
    poller.save_to_database(bad)
    monkeypatch.setattr(main, "DB_PATH", db)
    client = TestClient(main.app, raise_server_exceptions=False)
    for path in ["/weather/current", "/weather/history?hours=720", "/weather/snotel-791"]:
        r = client.get(path)
        assert r.status_code == 200, (path, r.text)
        assert len(r.json()) >= 1


# --- the per-run heartbeat stamp -----------------------------------------------------

def heartbeat(db):
    path = db.parent / "stamp-weather.json"
    stamp = json.loads(path.read_text())
    at = datetime.fromisoformat(stamp.pop("at"))
    assert at.tzinfo is not None
    assert abs(datetime.now(timezone.utc) - at) < timedelta(minutes=1)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644  # the API user reads it through "other"
    return stamp


def test_a_good_run_writes_the_heartbeat(poller, db, upstream):
    upstream.answer = Response(200, SNOTEL_OK)
    poller.main()
    assert upstream.calls == 1
    assert heartbeat(db) == {"status": 200, "error": None, "upstream_down": False, "saved": 1}
    assert rows(db) == [("2026-11-20 22:00", None, 41.0, None)]


# HTTP answers: 5xx and 404 are SNOTEL's own outages (the live log since January has 500,
# 502, 503, 504 and an 8.5 h run of 404s that ended with no change on our side). Other 4xx
# mean it refused our request: a changed API, a ban, a rate limit.
@pytest.mark.parametrize("status, down", [(500, True), (502, True), (503, True), (504, True),
                                          (404, True), (400, False), (403, False),
                                          (429, False), (301, False)])
def test_an_http_error_writes_the_heartbeat(poller, db, upstream, status, down):
    upstream.answer = Response(status)
    poller.main()
    assert upstream.calls == 1  # one request a run, no retry
    assert heartbeat(db) == {"status": status, "error": None, "upstream_down": down, "saved": 0}
    assert rows(db) == []


@pytest.mark.parametrize("exc, down", [
    (requests.exceptions.ReadTimeout("read timed out"), True),
    (requests.exceptions.ConnectTimeout("connect timed out"), True),
    (requests.exceptions.ConnectionError("refused"), True),
    (requests.exceptions.SSLError("handshake"), True),
    (requests.exceptions.ChunkedEncodingError("dropped mid-body"), True),
    (requests.exceptions.InvalidURL("our config"), False),
    (requests.exceptions.MissingSchema("our config"), False),
    (requests.exceptions.TooManyRedirects("a loop"), False),
    (ConnectionError("the builtin, not requests'"), False),
    (KeyError("ours"), False),
])
def test_a_request_that_raised_writes_the_heartbeat(poller, db, upstream, exc, down):
    upstream.answer = exc
    poller.main()
    assert upstream.calls == 1
    assert heartbeat(db) == {"status": None, "error": type(exc).__name__,
                             "upstream_down": down, "saved": 0}


def test_a_200_we_cannot_read_writes_the_heartbeat(poller, db, upstream):
    upstream.answer = Response(200, bad_json=True)
    poller.main()
    assert heartbeat(db) == {"status": 200, "error": "JSONDecodeError", "upstream_down": False,
                             "saved": 0}


def test_a_200_with_a_malformed_reading_says_nothing_saved(poller, db, upstream):
    upstream.answer = Response(200, [{"data": []}])
    poller.main()
    assert heartbeat(db) == {"status": 200, "error": None, "upstream_down": False, "saved": 0}


def test_a_failed_db_write_still_writes_the_heartbeat_and_fails_the_run(poller, db, upstream):
    """The heartbeat must not paper over our own failure: it says the upstream answered and
    nothing was saved, and the run still exits with the traceback."""
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE weather_data")
    upstream.answer = Response(200, SNOTEL_OK)
    with pytest.raises(sqlite3.OperationalError):
        poller.main()
    assert heartbeat(db) == {"status": 200, "error": None, "upstream_down": False, "saved": 0}


def test_a_heartbeat_write_failure_does_not_stop_the_poll(poller, db, upstream, capsys):
    """The row matters more than the stamp: an unwritable stamp is printed, the row is saved,
    and no temp file is left behind."""
    (db.parent / "stamp-weather.json").mkdir()  # os.replace onto a directory fails
    upstream.answer = Response(200, SNOTEL_OK)
    poller.main()
    assert len(rows(db)) == 1
    assert "ERROR writing stamp-weather.json" in capsys.readouterr().out
    assert sorted(p.name for p in db.parent.iterdir()) == ["stamp-weather.json", "traffic.db"]


def test_the_temp_file_never_matches_the_backup_sweep(poller, db, upstream, monkeypatch):
    """The nightly sweep uploads traffic*.db* from data/: the stamp and its temp must not match."""
    seen = []
    real_replace = poller.os.replace

    def spy(src, dst):
        seen.append((Path(src).name, Path(dst).name))
        return real_replace(src, dst)
    monkeypatch.setattr(poller.os, "replace", spy)
    upstream.answer = Response(502)
    poller.main()
    assert len(seen) == 1
    for name in seen[0]:
        assert not Path(name).match("traffic*.db*")
    assert seen[0][1] == "stamp-weather.json"
    assert [p.name for p in db.parent.iterdir() if "stamp" in p.name] == ["stamp-weather.json"]


def test_an_outage_seen_by_the_poller_is_degraded_in_health(poller, db, upstream, monkeypatch):
    """End to end: the poller's own stamp, read by the API. Stale weather plus a 502 run is
    degraded, not failing; the same stale weather after a 200 run that saved nothing is red."""
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO weather_data (station_id, measured_at, recorded_at)"
                     " VALUES ('snotel-791', '2026-11-16 19:00', ?)",
                     ((datetime.now() - timedelta(hours=5)).isoformat(),))
    monkeypatch.setattr(main, "DB_PATH", db)
    client = TestClient(main.app, client=("127.0.0.1", 50000))

    upstream.answer = Response(502)
    poller.main()
    body = client.get("/internal/health").json()
    assert "weather" in body["degraded"]
    assert "weather" not in body["failing"] and "weather_poller" not in body["failing"]

    upstream.answer = Response(200, [{"data": []}])
    poller.main()
    body = client.get("/internal/health").json()
    assert "weather" in body["failing"]


def snotel(**elements):
    """An AWDB answer: element code -> [(date, value), ...]."""
    return [{"stationTriplet": "791:WA:SNTL", "data": [
        {"stationElement": {"elementCode": code},
         "values": [{"date": d, "value": v} for d, v in values]}
        for code, values in elements.items()]}]


ONE_HOUR = {
    "depth an hour behind": (
        snotel(TOBS=[("2026-11-20 21:00", 30.1), ("2026-11-20 22:00", 29.5)],
               PREC=[("2026-11-20 21:00", 20.1), ("2026-11-20 22:00", 20.2)],
               SNWD=[("2026-11-20 20:00", 39.0), ("2026-11-20 21:00", 40.0)]),
        ("2026-11-20 21:00", 30.1, 40.0, 20.1)),
    "temperature an hour behind": (
        snotel(TOBS=[("2026-11-20 20:00", 30.5), ("2026-11-20 21:00", 30.1)],
               PREC=[("2026-11-20 21:00", 20.1), ("2026-11-20 22:00", 20.2)],
               SNWD=[("2026-11-20 21:00", 40.0), ("2026-11-20 22:00", 41.0)]),
        ("2026-11-20 21:00", 30.1, 40.0, 20.1)),
    "a null value at the newest hour": (
        snotel(TOBS=[("2026-11-20 21:00", 30.1), ("2026-11-20 22:00", None)],
               SNWD=[("2026-11-20 21:00", 40.0), ("2026-11-20 22:00", 41.0)]),
        ("2026-11-20 21:00", 30.1, 40.0, None)),
    "values out of date order": (
        snotel(TOBS=[("2026-11-20 22:00", 29.5), ("2026-11-20 21:00", 30.1)],
               SNWD=[("2026-11-20 22:00", 41.0), ("2026-11-20 21:00", 40.0)]),
        ("2026-11-20 22:00", 29.5, 41.0, None)),
    "an element that stopped reporting hours ago": (
        snotel(TOBS=[(f"2026-11-20 {h}:00", float(h)) for h in range(16, 23)],
               SNWD=[("2026-11-20 16:00", 40.0)]),
        ("2026-11-20 22:00", 22.0, None, None)),
    "every element at the same hour": (  # the positive control: nothing to separate
        snotel(TOBS=[("2026-11-20 21:00", 30.1), ("2026-11-20 22:00", 29.5)],
               PREC=[("2026-11-20 21:00", 20.1), ("2026-11-20 22:00", 20.2)],
               SNWD=[("2026-11-20 21:00", 40.0), ("2026-11-20 22:00", 41.0)]),
        ("2026-11-20 22:00", 29.5, 41.0, 20.2)),
}


@pytest.mark.parametrize("answer, row", ONE_HOUR.values(), ids=ONE_HOUR.keys())
def test_a_saved_row_holds_readings_from_one_measurement_hour(poller, db, upstream, answer, row):
    """Each element's own newest value used to go into one row with measured_at from TOBS,
    so a lagging element put the previous hour's reading under the newest hour. Now a row
    is one hour, the newest that every reporting element has, so a lagging element is not
    saved as missing either (that row could become the 4 pm baseline and blank the totals)."""
    upstream.answer = Response(200, answer)
    poller.main()
    assert rows(db) == [row]


def test_a_poll_before_depth_arrives_does_not_blank_the_4pm_baseline(poller, db, upstream,
                                                                     monkeypatch):
    """End to end. A poll in the 16:00 hour sees temperature and precip for 16:00 but depth
    only up to 15:00; the next poll sees all of 16:00; later, 18:00. A 16:00 row without
    depth would be picked as the 4 pm baseline (first row of the hour) and every total
    until the next 4 pm would be null. The totals now come from the gauge: 0.2 in of water
    at 10 to 1."""
    day = station_day(1)  # yesterday: its 18:00 is past and well inside the 720 h window
    hours = lambda *hs: [(f"{day} {h}:00", v) for h, v in hs]  # noqa: E731
    upstream.answer = Response(200, snotel(TOBS=hours((15, 30.0), (16, 30.0)),
                                           PREC=hours((15, 20.0), (16, 20.0)),
                                           SNWD=hours((15, 39.0))))
    poller.main()
    upstream.answer = Response(200, snotel(TOBS=hours((15, 30.0), (16, 30.0)),
                                           PREC=hours((15, 20.0), (16, 20.0)),
                                           SNWD=hours((15, 39.0), (16, 40.0))))
    poller.main()
    upstream.answer = Response(200, snotel(TOBS=hours((16, 30.0), (17, 29.0), (18, 28.0)),
                                           PREC=hours((16, 20.0), (17, 20.1), (18, 20.2)),
                                           SNWD=hours((16, 40.0), (17, 42.0), (18, 43.0))))
    poller.main()
    assert all(depth is not None for _, _, depth, _ in rows(db))
    monkeypatch.setattr(main, "DB_PATH", db)
    # the route card's since-4pm is read at 18:30 that day, before the next 4 pm
    evening = datetime.fromisoformat(f"{day} 18:30")
    monkeypatch.setattr(main, "snotel_now", lambda: evening)
    client = TestClient(main.app)
    newest = client.get("/weather/history?hours=720").json()[-1]
    assert (newest["measured_at"], newest["snow_accum_inches"]) == (f"{day} 18:00", 2.0)
    assert client.get("/weather/current").json()[0]["snow_accum_inches"] == 2.0
