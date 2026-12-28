"""New snow and rain from the station's precipitation gauge.

An hour's precipitation is the gauge's rise in that hour; at or below 34 F it is snow at
10 in of snow per inch of water, above 34 F it is rain. The depth sensor does not count:
the pack settles while it snows. Every weather endpoint gives the same figures."""
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main
from tests import seeded

WEEK = Path(__file__).parent / "snotel_791_week.json"


def make_db(tmp_path, monkeypatch, readings, station_now):
    """A database holding `readings`: (measured_at, temperature_f, snow_depth_inches,
    total_precip_inches), each polled once, 15 min after it was measured."""
    path = tmp_path / "traffic.db"
    conn = sqlite3.connect(path)
    conn.executescript(seeded.SCHEMA)
    conn.executemany(
        "INSERT INTO weather_data (station_id, station_name, station_elevation, station_type,"
        " temperature_f, snow_depth_inches, total_precip_inches, measured_at, recorded_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(*seeded.STATION, temp, depth, precip, measured,
          (datetime.fromisoformat(measured) + timedelta(hours=8, minutes=15)).isoformat())
         for measured, temp, depth, precip in readings])
    conn.commit()
    conn.close()
    monkeypatch.setattr(main, "DB_PATH", path)
    monkeypatch.setattr(main, "snotel_now", lambda: station_now)
    return TestClient(main.app)


def evening(temps, depths, gauge):
    """Hourly readings on 2026-12-20 from 16:00 on."""
    return [(f"2026-12-20 {16 + i}:00", t, d, p)
            for i, (t, d, p) in enumerate(zip(temps, depths, gauge))]


def since_4pm(client):
    """The newest reading's (snow, rain) since 4 pm from each endpoint that gives one."""
    current = [w for w in client.get("/weather/current").json() if w["station_type"] == "base"]
    station = client.get("/weather/snotel-791").json()
    history = client.get("/weather/history?hours=24").json()[-1]
    return {name: (r["snow_accum_inches"], r["rain_accum_inches"])
            for name, r in [("current", current[0]), ("station", station), ("history", history)]}


def test_cold_precipitation_with_no_depth_gain_is_snow(tmp_path, monkeypatch):
    """0.3 in of water at 30 to 32 F while the pack settles: 3 in of snow, no rain."""
    client = make_db(tmp_path, monkeypatch, evening(
        temps=[31.0, 30.0, 32.0, 31.5, 30.5],
        depths=[50.0, 50.0, 49.0, 50.0, 50.0],
        gauge=[10.0, 10.1, 10.2, 10.3, 10.3]), datetime(2026, 12, 20, 21, 0))
    assert since_4pm(client) == {name: (3.0, 0.0) for name in ["current", "station", "history"]}


def test_warm_precipitation_is_rain(tmp_path, monkeypatch):
    """0.3 in of water at 38 F is rain, even when the depth sensor reads 2 in higher."""
    client = make_db(tmp_path, monkeypatch, evening(
        temps=[38.0, 38.0, 38.0, 38.0],
        depths=[50.0, 51.0, 52.0, 52.0],
        gauge=[10.0, 10.1, 10.2, 10.3]), datetime(2026, 12, 20, 20, 0))
    assert since_4pm(client) == {name: (0.0, 0.3) for name in ["current", "station", "history"]}


def test_a_gauge_dip_adds_nothing_twice(tmp_path, monkeypatch):
    """The gauge goes 10.0, 10.2, 10.1, 10.2, 10.3: 0.3 in of water, not 0.4."""
    client = make_db(tmp_path, monkeypatch, evening(
        temps=[30.0] * 5, depths=[50.0] * 5,
        gauge=[10.0, 10.2, 10.1, 10.2, 10.3]), datetime(2026, 12, 20, 21, 0))
    assert since_4pm(client)["current"] == (3.0, 0.0)
    hours = [r["hour_snow_inches"] for r in client.get("/weather/history?hours=24").json()]
    assert hours == [0.0, 2.0, 0.0, 0.0, 1.0]


def test_a_missing_reading_adds_nothing_and_breaks_nothing(tmp_path, monkeypatch):
    """An hour with no temperature adds nothing; an hour with no gauge reading adds nothing,
    and the next hour's rise counts from the last reading there was."""
    client = make_db(tmp_path, monkeypatch, evening(
        temps=[30.0, None, 30.0, 30.0, 30.0],
        depths=[50.0, 50.0, None, 50.0, 50.0],
        gauge=[10.0, 10.1, None, 10.3, 10.3]), datetime(2026, 12, 20, 21, 0))
    rows = client.get("/weather/history?hours=24").json()
    assert [r["hour_snow_inches"] for r in rows] == [0.0, 0.0, 0.0, 2.0, 0.0]
    assert since_4pm(client)["current"] == (2.0, 0.0)


# --- the real week ----------------------------------------------------------------

def real_week(tmp_path, monkeypatch):
    """The station's week of 2026-12-21 to 12-28 as /weather/history?hours=168 gave it on
    2026-12-28 at 04:4x PST. That answer has no gauge readings, only each hour's precipitation
    since 4 pm (rain + density x snow); the gauge in the file is rebuilt from those, with the
    4 pm reading of 12-20 before the first hour. The hour before each 4 pm is not in them."""
    readings = [tuple(r) for r in json.loads(WEEK.read_text())]
    return make_db(tmp_path, monkeypatch, readings, datetime(2026, 12, 28, 4, 45))


def total(rows, end, hours):
    return round(sum(r["hour_snow_inches"] for r in rows
                     if end - timedelta(hours=hours) < datetime.fromisoformat(r["measured_at"]) <= end), 2)


def test_the_real_week_against_the_resort_report(tmp_path, monkeypatch):
    """The resort reported 24 h 2 in, 48 h 15 in, 7 days 42 in at 12-27 19:30. The gauge
    gave 3.9 in of water in those 7 days, all at or below 32.7 F: 39 in at 10 to 1."""
    rows = real_week(tmp_path, monkeypatch).get("/weather/history?hours=168").json()
    end = datetime(2026, 12, 27, 19, 30)
    assert [total(rows, end, h) for h in (24, 48, 168)] == [5.0, 9.0, 39.0]
    assert all(r["rain_accum_inches"] == 0 and r["hour_rain_inches"] == 0 for r in rows)


def test_the_real_week_periods_nest(tmp_path, monkeypatch):
    """At every hour of the week: since 4 pm <= 24 h <= 3 d <= 7 d."""
    rows = real_week(tmp_path, monkeypatch).get("/weather/history?hours=168").json()
    for r in rows:
        end = datetime.fromisoformat(r["measured_at"])
        figures = [r["snow_accum_inches"]] + [total(rows, end, h) for h in (24, 72, 168)]
        assert figures == sorted(figures), (r["measured_at"], figures)


@pytest.mark.parametrize("hours", [24, 168, 720])
def test_every_window_gives_an_hour_the_same_figure(tmp_path, monkeypatch, hours):
    """An hour's snow does not depend on how much history was asked for."""
    client = real_week(tmp_path, monkeypatch)
    week = {r["measured_at"]: r for r in client.get("/weather/history?hours=168").json()}
    for r in client.get(f"/weather/history?hours={hours}").json():
        if r["measured_at"] in week:
            mine = week[r["measured_at"]]
            assert (r["hour_snow_inches"], r["snow_accum_inches"]) == \
                (mine["hour_snow_inches"], mine["snow_accum_inches"]), r["measured_at"]
