"""poller/poll_gmaps.py: a route whose durations are not whole seconds in a sane range is
skipped and logged; the other routes of the same poll are still saved. A missing duration
used to be saved as a 0 min "open" road, a negative one as negative minutes, and one
fractional duration threw away the whole poll.

No test here reaches the network: requests.post is replaced, and poll_gmaps reads a stub
config instead of the real one, which would load .env."""
import importlib
import sqlite3
import sys
import types
from pathlib import Path

import pytest

from tests import seeded

POLLER = Path(__file__).resolve().parents[2] / "poller"

GOOD_ROUTE = {"id": "good-route", "name": "Good Route", "origin": "Monroe, WA",
              "destination": "Stevens Pass Ski Area, WA"}
TEST_ROUTE = {"id": "test-route", "name": "Test Route", "origin": "Redmond, WA",
              "destination": "Stevens Pass Ski Area, WA",
              "waypoints": [{"location": "Monroe, WA", "name": "Monroe"}]}


class Answer:
    status_code = 200

    def __init__(self, body):
        self.body = body
        self.text = "(body)"

    def json(self):
        return self.body


def route(duration="5400s", static="5000s", legs=("2400s", "3000s")):
    r = {"distanceMeters": 120000}
    for key, value in (("duration", duration), ("staticDuration", static)):
        if value is not MISSING:
            r[key] = value
    if legs is not None:
        r["legs"] = [{"duration": d} if d is not MISSING else {} for d in legs]
    return r


MISSING = object()


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "traffic.db"
    conn = sqlite3.connect(path)
    conn.executescript(seeded.SCHEMA)
    conn.close()
    return path


@pytest.fixture
def poll(db, monkeypatch):
    """Runs one poll of [GOOD_ROUTE, TEST_ROUTE]; the argument is TEST_ROUTE's first route,
    or with body=, Google's whole answer for it."""
    stub = types.SimpleNamespace(GOOGLE_MAPS_API_KEY="fake-key", DB_PATH=db,
                                 ROUTES=[GOOD_ROUTE, TEST_ROUTE], ARCHIVED_ROUTES=[])
    monkeypatch.setitem(sys.modules, "config", stub)
    monkeypatch.syspath_prepend(str(POLLER))
    monkeypatch.delitem(sys.modules, "poll_gmaps", raising=False)
    module = importlib.import_module("poll_gmaps")

    def run(test_route=None, body=None):
        def post(url, json=None, headers=None, timeout=None):
            if json["origin"]["address"] == GOOD_ROUTE["origin"]:
                return Answer({"routes": [route(duration="3000s", static="2900s", legs=None)]})
            return Answer(body if body is not None else {"routes": [test_route]})
        monkeypatch.setattr(module.requests, "post", post)
        module.main()
        with sqlite3.connect(db) as conn:
            return dict(conn.execute(
                "SELECT route_id, current_min FROM travel_times").fetchall())
    return run


BAD = {
    "duration missing": route(duration=MISSING),
    "duration negative": route(duration="-600s"),
    "duration fractional": route(duration="3600.5s"),
    "duration not seconds": route(duration="90m"),
    "duration a number": route(duration=5400),
    "duration zero": route(duration="0s"),
    "duration too long": route(duration=f"{1001 * 60}s"),
    "static duration missing": route(static=MISSING),
    "static duration negative": route(static="-5000s"),
    "static duration fractional": route(static="5000.25s"),
    "leg duration missing": route(legs=("2400s", MISSING)),
    "leg duration negative": route(legs=("2400s", "-3000s")),
    "leg duration fractional": route(legs=("2400.5s", "3000s")),
    "empty route": {},
}


@pytest.mark.parametrize("answer", BAD.values(), ids=BAD.keys())
def test_malformed_route_is_skipped_and_the_rest_saved(poll, answer, capsys):
    assert poll(answer) == {"good-route": 50}
    assert "skipped Test Route" in capsys.readouterr().out


def test_good_route_is_saved(poll):
    """The positive control for the cases above: the same poll with a sane answer."""
    assert poll(route()) == {"good-route": 50, "test-route": 90}


def test_no_route_at_all_is_still_a_closed_road(poll):
    """An answer with no routes is how Google says the road is closed: that row stays."""
    assert poll(body={"routes": []}) == {"good-route": 50, "test-route": None}
