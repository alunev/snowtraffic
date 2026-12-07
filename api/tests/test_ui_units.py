"""The UI's own unit tests (ui/test, Node's built-in runner, no packages needed), run from
the API suite so the repo gate covers them; and every API call in ui/src goes through
fetchJson, which waits out a 429 or 503 instead of showing an error page."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parents[2] / "ui"


def test_ui_unit_tests_pass():
    node = shutil.which("node")
    if node is None:
        pytest.fail("node is not on PATH; the UI unit tests need it")
    files = sorted(str(p) for p in (UI / "test").glob("*.test.js"))
    assert files, "no UI unit tests found"
    r = subprocess.run([node, "--test", "--test-reporter=tap", *files], cwd=UI,
                       capture_output=True, text=True, timeout=120)
    ran = re.search(r"^# tests (\d+)$", r.stdout, re.M)
    assert r.returncode == 0 and ran and int(ran.group(1)) > 0, r.stdout[-3000:] + r.stderr


def test_every_api_call_goes_through_fetch_json():
    bare = [f"{p.relative_to(UI)}:{n}" for p in sorted((UI / "src").rglob("*.js*"))
            if p.name != "api.js"
            for n, line in enumerate(p.read_text().splitlines(), 1)
            if re.search(r"(?<![\w.])fetch\(", line)]
    assert bare == [], f"call fetchJson from src/api.js instead of fetch(): {bare}"


def test_views_that_refetch_apply_only_their_newest_answer():
    """The segments chart and the weather chart refetch when the user changes the range or
    route; a slow answer still retrying after a 429 must not replace the newer one, so those
    requests go through latestOnly (tested in ui/test/api.test.js), not fetchJson directly."""
    for name, path in [("App.jsx", "/segments/"), ("components/WeatherChart.jsx", "/weather/history")]:
        src = (UI / "src" / name).read_text()
        assert "latestOnly()" in src, name
        calls = re.findall(r"(\w+)\(`" + re.escape(path), src)
        assert calls and "fetchJson" not in calls, (name, calls)
