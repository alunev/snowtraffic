"""FastAPI backend for serving travel time data."""
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import ipaddress
import json
import logging
import os
import shutil
import sqlite3
import stat
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from pydantic import BaseModel

# Add poller to path to import the route lists. Import routes, never config:
# config loads .env, and the API process must not hold the Google Maps key.
sys.path.insert(0, str(Path(__file__).parent.parent / "poller"))
from routes import ROUTES, ARCHIVED_ROUTES

# Database path
DB_PATH = Path(__file__).parent.parent / "data" / "traffic.db"

# /health inputs. The stamps are written by /opt/backup-snowtraffic.sh (0644, readable by the API user).
BACKUPS_DIR = DB_PATH.parent / "backups"
DISK_PATH = "/"
# The weather poller writes stamp-weather.json next to traffic.db on every run (0644).
WEATHER_STAMP_NAME = "stamp-weather.json"

# /health thresholds
TRAFFIC_MAX_AGE_MIN = 90   # two missed polls at */30
WEATHER_MAX_AGE_MIN = 60   # SNOTEL misses write no row, so 45 would fail on two hiccups
DISK_MAX_PCT = 80
BACKUP_MAX_AGE_H = 26      # nightly at 02:10 UTC
OFFBOX_MAX_AGE_H = 36      # the off-box stamp is only rewritten after a verified upload
WEATHER_POLLER_MAX_AGE_MIN = 60  # the weather poller's stamp, rewritten every */15 run
WEATHER_POLLER_SKEW_MIN = 5      # a stamp further in the future than this is not fresh

# SNOTEL's measured_at is the station's local standard time, UTC-8 all year (the AWDB
# station record's dataTimeZone is -8.0; there is no daylight saving in it).
SNOTEL_TZ = timezone(timedelta(hours=-8))

# Query caps: 30 days (the UI's largest view) and 5000 rows per request
MAX_HOURS = 720
MAX_LIMIT = 5000

# Per-route endpoints answer only for these; archived and unknown ids are a 404
ACTIVE_ROUTE_IDS = {r["id"] for r in ROUTES if r["id"] not in ARCHIVED_ROUTES}

# No docs or schema in production, and no redirect built from the Host header
app = FastAPI(title="Snow Traffic API", version="1.0.0", docs_url=None, redoc_url=None,
              openapi_url=None, redirect_slashes=False)

# CORS Configuration
# For production, set CORS_ORIGINS environment variable to comma-separated list of allowed origins
# Example: CORS_ORIGINS=https://myapp.com,https://www.myapp.com
import os
cors_origins = os.getenv("CORS_ORIGINS", "http://localhost:3000,http://localhost:5173").split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=False,  # no cookies or auth to share
    allow_methods=["GET"],  # Read-only API
    allow_headers=["*"],
)


@app.exception_handler(sqlite3.Error)
def database_unavailable(request: Request, exc: sqlite3.Error):
    """A database the API cannot read, e.g. a hot journal left by a killed poller, which a
    read-only connection cannot roll back (the next poller run does): a JSON 503 the
    browser may retry, not a bare 500. The error text stays out of the public answer, and
    goes to the server log instead, so a real bug (a bad query is an sqlite3.Error too) is
    still seen."""
    logging.getLogger("uvicorn.error").error(
        "database error on %s: %r", request.url.path, exc)
    return JSONResponse(status_code=503, headers={"Retry-After": "60"},
                        content={"detail": "Database temporarily unavailable"})


# Headers a reverse proxy adds. A request carrying one came through nginx, whatever the
# peer address says (nginx itself connects from 127.0.0.1).
PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded")


def is_local_request(request: Request) -> bool:
    """True only for a client on this machine talking to the API directly."""
    if any(h in request.headers for h in PROXY_HEADERS):
        return False
    try:
        return ipaddress.ip_address(request.client.host).is_loopback
    except (AttributeError, ValueError):
        return False


class LocalOnlyInternalPaths:
    """Every /internal/ path answers only a direct local client; anyone else gets the same
    404 as a path that does not exist. In the app, so it holds without nginx's own block.
    A middleware rather than a Request argument on the route: a route that takes the raw
    Request counts as reading query args (tests/test_query_params.py)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] == "http" and scope["path"].startswith("/internal/")
                and not is_local_request(Request(scope))):
            response = JSONResponse(status_code=404, content={"detail": "Not Found"})
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


app.add_middleware(LocalOnlyInternalPaths)


# Models
class TravelTimeRecord(BaseModel):
    """Single travel time record."""
    id: int
    route_id: str
    route_name: str
    current_min: Optional[int]
    average_min: Optional[int]
    recorded_at: str
    wsdot_updated_at: Optional[str]


class CurrentStatus(BaseModel):
    """Current status for a route."""
    route_id: str
    route_name: str
    current_min: Optional[int]
    average_min: Optional[int]
    delta_min: Optional[int]
    delta_percent: Optional[float]
    last_updated: str
    status: str  # "open" or "closed"


class RouteInfo(BaseModel):
    """Information about a tracked route."""
    route_id: str
    route_name: str
    record_count: int
    first_recorded: str
    last_recorded: str


class SegmentRecord(BaseModel):
    """Single segment record."""
    segment_from: str
    segment_to: str
    duration_min: Optional[int]
    recorded_at: str


# Helper functions
def get_db_connection():
    """Get database connection."""
    if not DB_PATH.exists():
        raise HTTPException(
            status_code=500,
            detail="Database not found. Run poller/init_db.py first."
        )
    # Read-only: the API never writes; the pollers own the database
    return sqlite3.connect(f"{DB_PATH.resolve().as_uri()}?mode=ro", uri=True)


def snotel_now() -> datetime:
    """Now on the SNOTEL station clock, naive like the measured_at it is compared with."""
    return datetime.now(SNOTEL_TZ).replace(tzinfo=None)


# New snow is estimated from the station's precipitation gauge, not its depth sensor: the
# pack settles while it snows, so the depth gain undercounts new snow.
SNOW_MAX_TEMP_F = 34.0  # precipitation in an hour at or below this is snow, above it rain
SNOW_PER_WATER = 10.0   # inches of new snow per inch of water
MAX_WATER_PER_HOUR = 1.0  # a faster rise is a bad gauge reading, not precipitation
GAUGE_LOOKBACK = timedelta(hours=24)


def read_gauge(cursor, station_id: str, start: datetime) -> list:
    """(measured_at, time, temperature_f, total_precip_inches) of the station's readings from
    `start` on, oldest first; for an hour polled more than once, the newest poll's values."""
    cursor.execute("""
        SELECT measured_at, temperature_f, total_precip_inches, MAX(recorded_at)
        FROM weather_data
        WHERE station_id = ?
        AND measured_at IS NOT NULL
        AND measured_at >= ?
        GROUP BY measured_at
    """, (station_id, start.strftime('%Y-%m-%d')))
    readings = [(m, datetime.fromisoformat(m), temp, precip)
                for m, temp, precip, _ in cursor.fetchall()]
    return sorted((r for r in readings if r[1] >= start), key=lambda r: r[1])


def snow_and_rain(readings: list) -> list:
    """(new snow, rain) in inches for the hour that ends at each reading of read_gauge.
    The hour's precipitation is the gauge's rise above its highest reading of the 24 h
    before, so a reading that dips and comes back adds nothing twice. At or below 34 F it
    fell as snow, at 10 in of snow per inch of water; above 34 F as rain. A reading with no
    gauge value, or with no reading before it, adds nothing; one with no temperature adds
    nothing and its rise is not counted later either. A rise of more than 1 in of water an
    hour is a bad reading: it adds nothing and is not taken as the gauge's highest. The
    reading after a bad one adds nothing and is the gauge's level from then on, so a shift
    that holds (gauge maintenance) is never counted as snow."""
    result, gauge = [], []
    for i, (_, at, temp, precip) in enumerate(readings):
        highest, last_at, after_bad = None, None, False
        j = i - 1
        while j >= 0 and readings[j][1] >= at - GAUGE_LOOKBACK:
            if gauge[j] is not None:
                last_at = last_at or readings[j][1]
                if highest is None or gauge[j] > highest:
                    highest = gauge[j]
            elif last_at is None and readings[j][3] is not None:
                after_bad = True
            j -= 1
        water = 0.0
        if precip is not None and highest is not None and not after_bad:
            hours = max(1.0, (at - last_at).total_seconds() / 3600)
            if precip - highest > MAX_WATER_PER_HOUR * hours:
                precip = None
            elif temp is not None:
                water = max(0.0, precip - highest)
        gauge.append(precip)
        if water and temp <= SNOW_MAX_TEMP_F:
            result.append((round(water * SNOW_PER_WATER, 2), 0.0))
        else:
            result.append((0.0, round(water, 2)))
    return result


def four_pm_before(at: datetime) -> datetime:
    """The 4 pm (lifts closed) that a reading's since-4pm totals count from: that day's
    from 4 pm on, else the day before's."""
    four_pm = at.replace(hour=16, minute=0, second=0, microsecond=0)
    return four_pm if at >= four_pm else four_pm - timedelta(days=1)


def snow_by_hour(readings: list) -> dict:
    """For each reading of read_gauge, by measured_at: its hour's new snow and rain, and the
    sums of those since its 4 pm (the hours after that 4 pm, up to and including its own)."""
    figures = {}
    day, snow_total, rain_total = None, 0.0, 0.0
    for (measured_at, at, _, _), (snow, rain) in zip(readings, snow_and_rain(readings)):
        start = four_pm_before(at)
        if start != day:
            day, snow_total, rain_total = start, 0.0, 0.0
        if at > start:
            snow_total += snow
            rain_total += rain
        figures[measured_at] = {
            "hour_snow_inches": snow,
            "hour_rain_inches": rain,
            "snow_accum_inches": round(snow_total, 2),
            "rain_accum_inches": round(rain_total, 2),
        }
    return figures


def since_4pm(cursor, station_id: str, measured_at: str) -> dict:
    """Snow and rain since the last 4 pm, for the station's newest reading, measured at
    `measured_at`: none while that reading is from before the last 4 pm (the station is
    behind), as the Snow Report counts it."""
    four_pm = four_pm_before(datetime.fromisoformat(measured_at))
    if four_pm < four_pm_before(snotel_now()):
        return {"snow_accum_inches": 0.0, "rain_accum_inches": 0.0}
    start = four_pm - GAUGE_LOOKBACK
    figures = snow_by_hour(read_gauge(cursor, station_id, start))[measured_at]
    return {k: figures[k] for k in ("snow_accum_inches", "rain_accum_inches")}


def require_active_route(route_id: str):
    """404 for an archived or unknown route id, before any query runs."""
    if route_id not in ACTIVE_ROUTE_IDS:
        raise HTTPException(status_code=404, detail="Route not found")


def row_to_dict(cursor, row):
    """Convert SQLite row to dictionary."""
    return {col[0]: row[idx] for idx, col in enumerate(cursor.description)}


# API Endpoints
@app.get("/")
def read_root():
    """Root endpoint."""
    return {
        "message": "Snow Traffic API",
        "endpoints": {
            "/routes": "List all tracked routes",
            "/current": "Get current status for all routes",
            "/current/{route_id}": "Get current status for specific route",
            "/history/{route_id}": "Get historical data for a route",
            "/segments/{route_id}": "Get segment-by-segment historical data for a route",
            "/health": "200 when pollers, disk and backups are fresh, else 503",
        }
    }


def _age_min(newest: Optional[str]) -> Optional[int]:
    """Minutes since a poller timestamp (naive datetime.now(), as the pollers write)."""
    if newest is None:
        return None
    return int((datetime.now() - datetime.fromisoformat(newest)).total_seconds() // 60)


class _BadStamp(ValueError):
    """A stamp that is there but cannot be used; the message is the detail row."""


def _read_text_nofollow(path: Path) -> str:
    """A regular file's text. data/ is writable by the poller user, so a name there is
    never followed as a symlink, and a FIFO is refused instead of blocking the open."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _BadStamp(f"{path.name} unreadable: not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(65536).decode()
    finally:
        os.close(fd)


def _read_stamp(path: Path) -> dict:
    """A stamp as a dict with an aware `at`; raises ValueError on a bad stamp."""
    name = path.name
    try:
        stamp = json.loads(_read_text_nofollow(path))
        at = datetime.fromisoformat(stamp["at"])
    except FileNotFoundError:
        raise _BadStamp(f"{name} missing")
    except _BadStamp:
        raise
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as e:
        raise _BadStamp(f"{name} unreadable: {type(e).__name__}")
    if at.tzinfo is None:
        raise _BadStamp(f"{name} unreadable: at has no timezone")
    stamp["at"] = at
    return stamp


def _age_h(at: datetime) -> float:
    return round((datetime.now(timezone.utc) - at).total_seconds() / 3600, 1)


def _read_weather_stamp() -> dict:
    """The weather poller's last run: {"at", "status", "error", "upstream_down", "saved"};
    ValueError if bad. The poller decides upstream_down: it holds the exception's type."""
    name = WEATHER_STAMP_NAME
    stamp = _read_stamp(DB_PATH.parent / name)
    status, error, saved = stamp.get("status"), stamp.get("error"), stamp.get("saved")
    if type(stamp.get("upstream_down")) is not bool:
        raise _BadStamp(f"{name} unreadable: upstream_down is {stamp.get('upstream_down')!r}")
    if status is not None and type(status) is not int:
        raise _BadStamp(f"{name} unreadable: status is {status!r}")
    if error is not None and not isinstance(error, str):
        raise _BadStamp(f"{name} unreadable: error is {error!r}")
    if type(saved) is not int:
        raise _BadStamp(f"{name} unreadable: saved is {saved!r}")
    return stamp


def check_health():
    """Freshness of every moving part: (failing rows, detail body). body["degraded"] lists
    what is stale but not ours to fix (the snow source down); it never fails the check."""
    failing = []
    degraded = []
    body = {"degraded": degraded}
    weather_age = None

    active_routes = [r["id"] for r in ROUTES if r["id"] not in ARCHIVED_ROUTES]
    try:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            traffic = {}
            for route_id in active_routes:
                cursor.execute(
                    "SELECT MAX(recorded_at) FROM travel_times WHERE route_id = ?", (route_id,))
                age = _age_min(cursor.fetchone()[0])
                traffic[route_id] = age
                if age is None or age > TRAFFIC_MAX_AGE_MIN:
                    failing.append(f"traffic:{route_id}")
            body["traffic_age_min"] = traffic

            # The newest row by id, not MAX(recorded_at): recorded_at has no index, so MAX reads
            # every row on every uncached call. The weather poller stamps recorded_at with the
            # time of the insert, so the newest id carries the newest recorded_at.
            cursor.execute("SELECT recorded_at FROM weather_data ORDER BY id DESC LIMIT 1")
            row = cursor.fetchone()
            weather_age = _age_min(row[0] if row else None)
            body["weather_age_min"] = weather_age
        finally:
            conn.close()
    except (sqlite3.Error, HTTPException, ValueError) as e:
        # e.g. a hot journal left by a crashed poller makes a read-only open fail
        body["db_error"] = str(getattr(e, "detail", e))
        failing.append("db")
    else:
        _check_weather(weather_age, failing, degraded, body)

    usage = shutil.disk_usage(DISK_PATH)
    disk_pct = round(100 * usage.used / (usage.used + usage.free), 1)  # df's Use%
    body["disk_pct"] = disk_pct
    if disk_pct > DISK_MAX_PCT:
        failing.append("disk")

    try:
        snapshot = _read_stamp(BACKUPS_DIR / "stamp-snapshot.json")
        body["backup_age_h"] = _age_h(snapshot["at"])
        body["backup_check"] = snapshot.get("integrity_check")
        if body["backup_age_h"] > BACKUP_MAX_AGE_H:
            failing.append("backup_age")
        if body["backup_check"] != "ok":
            failing.append("backup_check")
    except ValueError as e:
        body["backup_age_h"] = None
        body["backup_check"] = str(e)
        failing.append("backup_stamp")

    try:
        body["offbox_age_h"] = _age_h(_read_stamp(BACKUPS_DIR / "stamp-offbox.json")["at"])
        if body["offbox_age_h"] > OFFBOX_MAX_AGE_H:
            failing.append("offbox_age")
    except ValueError as e:
        body["offbox_age_h"] = None
        body["offbox_error"] = str(e)
        failing.append("offbox_stamp")

    return failing, body


def _check_weather(weather_age, failing, degraded, body):
    """Stale weather is red only when our side is at fault. The poller's stamp says whether it
    still runs and how the snow source answered: a live poller and a source that is down is
    degraded however long it lasts, since a red check for the whole outage hides a real one."""
    try:
        stamp = _read_weather_stamp()
        poller_age = _age_min_utc(stamp["at"])
        body["weather_poller_age_min"] = poller_age
        body["weather_upstream"] = {"status": stamp["status"], "error": stamp["error"],
                                    "down": stamp["upstream_down"]}
        body["weather_saved"] = stamp["saved"]
        poller_fresh = -WEATHER_POLLER_SKEW_MIN <= poller_age <= WEATHER_POLLER_MAX_AGE_MIN
    except ValueError as e:
        body["weather_poller_age_min"] = None
        body["weather_poller_error"] = str(e)
        stamp, poller_fresh = None, False

    if weather_age is not None and weather_age <= WEATHER_MAX_AGE_MIN:
        if not poller_fresh:
            degraded.append("weather_poller")  # rows are fresh, so the poller does run
    elif not poller_fresh:
        failing.append("weather_poller")
    elif stamp["upstream_down"]:
        degraded.append("weather")
    else:
        failing.append("weather")


def _age_min_utc(at: datetime) -> int:
    return int((datetime.now(timezone.utc) - at).total_seconds() // 60)


@app.get("/health")
def get_health():
    """Public: exactly {"status":"ok"} (200) or {"status":"fail"} (503), no detail.
    His GCP uptime check matches the bytes "status":"ok"."""
    failing, _ = check_health()
    return JSONResponse(status_code=503 if failing else 200,
                        content={"status": "fail" if failing else "ok"})


@app.get("/internal/health")
def get_internal_health():
    """The same check with the detail: failing and degraded rows, ages, disk, db_error.
    LocalOnlyInternalPaths answers it only for a direct local client; nginx also refuses
    /api/internal/."""
    failing, body = check_health()
    return JSONResponse(
        status_code=503 if failing else 200,
        content={"status": "fail" if failing else "ok", "failing": failing, **body},
    )


@app.get("/routes", response_model=List[RouteInfo])
def get_routes():
    """Get list of all tracked routes with basic stats (excluding archived)."""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT
            route_id,
            route_name,
            COUNT(*) as record_count,
            MIN(recorded_at) as first_recorded,
            MAX(recorded_at) as last_recorded
        FROM travel_times
        GROUP BY route_id, route_name
        ORDER BY route_name
    """)

    routes = []
    for row in cursor.fetchall():
        # Skip archived routes
        if row[0] in ARCHIVED_ROUTES:
            continue
        routes.append(RouteInfo(
            route_id=row[0],
            route_name=row[1],
            record_count=row[2],
            first_recorded=row[3],
            last_recorded=row[4]
        ))

    conn.close()
    return routes


@app.get("/current", response_model=List[CurrentStatus])
def get_current_status():
    """Get current status for all routes (excluding archived)."""
    conn = get_db_connection()
    cursor = conn.cursor()

    # Get most recent record for each route
    cursor.execute("""
        SELECT
            route_id,
            route_name,
            current_min,
            average_min,
            recorded_at,
            wsdot_updated_at
        FROM travel_times
        WHERE (route_id, recorded_at) IN (
            SELECT route_id, MAX(recorded_at)
            FROM travel_times
            GROUP BY route_id
        )
        ORDER BY route_name
    """)

    statuses = []
    for row in cursor.fetchall():
        # Skip archived routes
        if row[0] in ARCHIVED_ROUTES:
            continue

        current = row[2]
        average = row[3]

        # Determine if route is open or closed
        status = "open" if current is not None else "closed"

        delta_min = None
        delta_percent = None
        if current is not None and average is not None and average > 0:
            delta_min = current - average
            delta_percent = round((delta_min / average) * 100, 1)

        statuses.append(CurrentStatus(
            route_id=row[0],
            route_name=row[1],
            current_min=current,
            average_min=average,
            delta_min=delta_min,
            delta_percent=delta_percent,
            last_updated=row[4],
            status=status
        ))

    conn.close()
    return statuses


@app.get("/current/{route_id}", response_model=CurrentStatus)
def get_current_status_by_route(route_id: str):
    """Get current status for a specific route."""
    require_active_route(route_id)
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT
            route_id,
            route_name,
            current_min,
            average_min,
            recorded_at,
            wsdot_updated_at
        FROM travel_times
        WHERE route_id = ?
        ORDER BY recorded_at DESC
        LIMIT 1
    """, (route_id,))

    row = cursor.fetchone()
    conn.close()

    if not row:
        raise HTTPException(status_code=404, detail="Route not found")

    current = row[2]
    average = row[3]

    # Determine if route is open or closed
    status = "open" if current is not None else "closed"

    delta_min = None
    delta_percent = None
    if current is not None and average is not None and average > 0:
        delta_min = current - average
        delta_percent = round((delta_min / average) * 100, 1)

    return CurrentStatus(
        route_id=row[0],
        route_name=row[1],
        current_min=current,
        average_min=average,
        delta_min=delta_min,
        delta_percent=delta_percent,
        last_updated=row[4],
        status=status
    )


@app.get("/history/{route_id}", response_model=List[TravelTimeRecord])
def get_history(
    route_id: str,
    hours: int = Query(24, ge=1, le=MAX_HOURS),
    limit: int = Query(MAX_LIMIT, ge=1, le=MAX_LIMIT)
):
    """
    Get historical data for a route.

    Args:
        route_id: Route ID to query
        hours: Number of hours to look back (default: 24)
        limit: Maximum number of records to return (default: 5000). The default is the cap,
            as for /segments, so a 30-day window (1440 polls at */30) is whole; MAX_HOURS
            bounds the answer.
    """
    require_active_route(route_id)
    conn = get_db_connection()
    cursor = conn.cursor()

    # Calculate cutoff time
    cutoff = datetime.now() - timedelta(hours=hours)

    cursor.execute("""
        SELECT
            id,
            route_id,
            route_name,
            current_min,
            average_min,
            recorded_at,
            wsdot_updated_at
        FROM travel_times
        WHERE route_id = ? AND recorded_at >= ?
        ORDER BY recorded_at DESC
        LIMIT ?
    """, (route_id, cutoff.isoformat(), limit))

    records = []
    for row in cursor.fetchall():
        records.append(TravelTimeRecord(
            id=row[0],
            route_id=row[1],
            route_name=row[2],
            current_min=row[3],
            average_min=row[4],
            recorded_at=row[5],
            wsdot_updated_at=row[6]
        ))

    conn.close()
    return records


@app.get("/segments/{route_id}")
def get_segments(
    route_id: str,
    hours: int = Query(24, ge=1, le=MAX_HOURS),
    limit: int = Query(MAX_LIMIT, ge=1, le=MAX_LIMIT)
):
    """
    Get segment-by-segment historical data for a route.

    Args:
        route_id: Route ID to query
        hours: Number of hours to look back (default: 24)
        limit: Maximum number of timestamps to return (default: 5000). The default is the cap,
            so the UI's 30-day view (1440 polls at */30) is whole; MAX_HOURS bounds the answer.

    Returns:
        List of records grouped by timestamp, each containing segments
    """
    require_active_route(route_id)
    conn = get_db_connection()
    cursor = conn.cursor()

    # Calculate cutoff time
    cutoff = datetime.now() - timedelta(hours=hours)

    # One query: every segment row at or after the oldest of the `limit` newest
    # timestamps (each such row belongs to one of them), grouped below.
    # Ties on segment_order keep insertion order, as the old per-timestamp loop did.
    cursor.execute("""
        SELECT recorded_at, segment_from, segment_to, duration_min
        FROM route_segments
        WHERE route_id = ? AND recorded_at >= (
            SELECT MIN(recorded_at) FROM (
                SELECT DISTINCT recorded_at
                FROM route_segments
                WHERE route_id = ? AND recorded_at >= ?
                ORDER BY recorded_at DESC
                LIMIT ?
            )
        )
        ORDER BY recorded_at DESC, segment_order, id
    """, (route_id, route_id, cutoff.isoformat(), limit))

    result = []
    for recorded_at, segment_from, segment_to, duration_min in cursor.fetchall():
        if not result or result[-1]["recorded_at"] != recorded_at:
            result.append({"recorded_at": recorded_at, "segments": []})
        result[-1]["segments"].append({
            "from": segment_from,
            "to": segment_to,
            "duration_min": duration_min
        })

    conn.close()
    return result


@app.get("/weather/current")
def get_current_weather():
    """
    Get latest weather data from all configured stations with on-the-fly accumulation calculation.

    Returns:
        List of weather records with current conditions and accumulation since 4pm
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    # Get most recent weather record for each station (by measured_at to dedupe)
    cursor.execute("""
        SELECT
            station_id,
            station_name,
            station_elevation,
            station_type,
            temperature_f,
            snow_depth_inches,
            total_precip_inches,
            measured_at,
            MAX(recorded_at) as recorded_at
        FROM weather_data
        WHERE measured_at IS NOT NULL
        AND (station_id, measured_at) IN (
            SELECT station_id, MAX(measured_at)
            FROM weather_data
            GROUP BY station_id
        )
        GROUP BY station_id, measured_at
        ORDER BY station_type, station_elevation
    """)

    weather = []
    for row in cursor.fetchall():
        weather.append({
            "station_id": row[0],
            "station_name": row[1],
            "station_elevation": row[2],
            "station_type": row[3],
            "temperature_f": row[4],
            "snow_depth_inches": row[5],
            **since_4pm(cursor, row[0], row[7]),
            "total_precip_inches": row[6],
            "measured_at": row[7],
            "last_updated": row[8]
        })

    conn.close()
    return weather


@app.get("/weather/history")
def get_weather_history(
    station_id: str = "snotel-791",
    hours: int = Query(24, ge=1, le=MAX_HOURS),
    limit: int = Query(MAX_LIMIT, ge=1, le=MAX_LIMIT)
):
    """
    Get hourly weather history for charting with on-the-fly accumulation calculation.

    Args:
        station_id: Station ID to query (default: snotel-791)
        hours: Number of hours to look back (default: 24)
        limit: Maximum number of hourly records to return (default: 5000)

    Returns:
        List of hourly weather records with calculated accumulations since 4pm
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    # The window is on measurement time, not poll time: a poll can store an hour that is
    # already old. measured_at is SNOTEL station time; datetime() reads its three stored
    # shapes ('YYYY-MM-DD HH:MM', with ':SS', date-only) as one, so the text compares exactly.
    # The plain text bound on the cutoff's date lets the (station_id, measured_at) index
    # skip older rows; it keeps every shape from that date on, and datetime() decides.
    cutoff = (snotel_now() - timedelta(hours=hours)).strftime('%Y-%m-%d %H:%M:%S')

    # Get raw weather data for the requested time period, grouped by measured_at to dedupe
    cursor.execute("""
        SELECT
            station_id,
            station_name,
            station_type,
            temperature_f,
            snow_depth_inches,
            total_precip_inches,
            measured_at,
            MAX(recorded_at) as recorded_at
        FROM weather_data
        WHERE station_id = ?
        AND measured_at IS NOT NULL
        AND measured_at >= ?
        AND datetime(measured_at) >= ?
        GROUP BY station_id, measured_at
        ORDER BY measured_at ASC
        LIMIT ?
    """, (station_id, cutoff[:10], cutoff, limit))

    raw_data = cursor.fetchall()

    # The gauge from 24 h before the first row's 4 pm on: each row's hour needs the 24 h
    # before it, and its since-4pm totals the hours since its 4 pm
    figures = {}
    if raw_data:
        first = min(datetime.fromisoformat(row[6]) for row in raw_data)
        figures = snow_by_hour(read_gauge(cursor, station_id, four_pm_before(first) - GAUGE_LOOKBACK))

    history = [{
        "station_id": row[0],
        "station_name": row[1],
        "station_type": row[2],
        "temperature_f": row[3],
        "snow_depth_inches": row[4],
        **figures[row[6]],
        "measured_at": row[6],
        "recorded_at": row[7]
    } for row in raw_data]

    conn.close()
    return history


@app.get("/weather/{station_id}")
def get_station_weather(station_id: str):
    """
    Get latest weather data for a specific station with on-the-fly accumulation calculation.

    Args:
        station_id: Station ID to query

    Returns:
        Weather record with current conditions and accumulation since 4pm
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    # Get most recent measurement for this station
    cursor.execute("""
        SELECT
            station_id,
            station_name,
            station_elevation,
            station_type,
            temperature_f,
            snow_depth_inches,
            total_precip_inches,
            measured_at,
            MAX(recorded_at) as recorded_at
        FROM weather_data
        WHERE station_id = ?
        AND measured_at IS NOT NULL
        GROUP BY station_id, measured_at
        ORDER BY measured_at DESC
        LIMIT 1
    """, (station_id,))

    row = cursor.fetchone()

    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Station not found")

    accum = since_4pm(cursor, station_id, row[7])
    conn.close()

    return {
        "station_id": row[0],
        "station_name": row[1],
        "station_elevation": row[2],
        "station_type": row[3],
        "temperature_f": row[4],
        "snow_depth_inches": row[5],
        **accum,
        "total_precip_inches": row[6],
        "measured_at": row[7],
        "last_updated": row[8]
    }


if __name__ == "__main__":
    import uvicorn
    # Loopback only: in production nginx is the one way in (see setup.sh)
    uvicorn.run(app, host="127.0.0.1", port=8000)
