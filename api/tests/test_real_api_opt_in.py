"""The billed Google Maps tests run only when asked for, and leak nothing when they do."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
import requests

from tests import test_real_google_maps_api as real

API_DIR = Path(__file__).resolve().parents[1]
SECRET = "SENTINEL-c0ffee-response-detail"


def collect(*args):
    env = {**os.environ, "GOOGLE_MAPS_API_KEY": "fake-key-for-collection"}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         *args, "tests/test_real_google_maps_api.py"],
        cwd=API_DIR, env=env, capture_output=True, text=True, timeout=120)


def test_a_key_in_the_environment_does_not_run_them():
    r = collect()
    assert "collected 2 items / 2 deselected / 0 selected" in r.stdout, r.stdout


def test_asking_for_the_marker_selects_them():
    """The positive control: the same collection with -m real_google finds both."""
    r = collect("-m", "real_google")
    assert "2 tests collected" in r.stdout and "deselected" not in r.stdout, r.stdout


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self.headers = {"X-Detail": SECRET}
        self._body = body
        self.text = repr(body)

    def json(self):
        return self._body


ROUTE = {"duration": "3600s", "staticDuration": "3500s", "distanceMeters": 1000, "note": SECRET}


@pytest.mark.parametrize("status, body", [
    (200, {"routes": [ROUTE], "note": SECRET}),
    (200, {"note": SECRET}),
    (400, {"error": {"message": SECRET}}),
    (403, {"error": {"message": SECRET}}),
])
@pytest.mark.parametrize("name", ["test_routes_api_basic_request",
                                  "test_routes_api_with_stevens_pass"])
def test_they_never_print_the_response(monkeypatch, capsys, status, body, name):
    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResponse(status, body))
    try:
        getattr(real.TestRealGoogleMapsAPI(), name)("fake-key")
        message = ""
    except (AssertionError, pytest.fail.Exception) as e:
        message = str(e)
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err + message
    assert "fake-key" not in out.out + out.err + message
