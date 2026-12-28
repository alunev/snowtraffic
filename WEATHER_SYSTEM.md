# Weather Data System Architecture

## Overview

The weather system fetches hourly data from SNOTEL stations and calculates snow accumulation since 4pm daily. This document describes the architecture decision to store raw data and calculate accumulations on-demand.

## Data Flow

```
SNOTEL API (AWDB)
      ↓
poll_weather.py (every 15 min)
      ↓
SQLite (RAW DATA ONLY)
      ↓
API endpoints (calculate on-demand)
      ↓
UI (displays accumulations)
```

## Architecture Decision: Raw Data Storage

### Why Store Only Raw Data?

**Database contains:**
- `temperature_f` (raw)
- `snow_depth_inches` (raw)
- `total_precip_inches` (raw)
- `measured_at` (timestamp from SNOTEL)
- `recorded_at` (when we saved it)

**Database does NOT contain:**
- ❌ `snow_accum_inches` (calculated)
- ❌ `rain_accum_inches` (calculated)
- ❌ `snow_density` (calculated)

### Benefits

1. **Single source of truth**: Raw SNOTEL measurements are the only stored data
2. **No stale calculations**: Accumulation logic can be updated without database migration
3. **Flexible time windows**: Can calculate accumulation for any baseline (4pm, midnight, etc.)
4. **Deduplication friendly**: Same measurement stored multiple times doesn't affect calculations

### Trade-offs

- **More API computation**: Each request recalculates accumulations
- **Acceptable because**: Read-heavy workload, calculations are simple arithmetic
- **Optimization if needed**: Add caching layer (5-15 min TTL)

## Accumulation Calculation Logic

New snow comes from the station's precipitation gauge (`total_precip_inches`), not its
depth sensor: the pack settles while it snows, so the depth gain undercounts new snow.
One definition in `api/main.py` (`snow_and_rain`, `snow_by_hour`) serves every endpoint:

- An hour's precipitation is the gauge's rise above its highest reading of the 24 h before,
  so a reading that dips and comes back adds nothing twice.
- At or below 34°F it is snow, at 10 in of snow per inch of water; above 34°F it is rain.
- An hour with no gauge reading or no temperature adds nothing. A rise of more than 1 in
  of water an hour is a bad reading: it adds nothing and is not taken as the gauge's highest;
  the reading after it adds nothing and sets the gauge's level from then on.
- "Since 4pm" is the sum of the hours after the last 4pm (station time), and 0 while the
  station has not reported since then; the UI's 24h, 3d and 7d are the sums of the hours in
  those periods, so they nest.

This is an estimate: the real snow-to-water ratio varies (5:1 to 15:1 and more), and the
station is at 3,940 ft, below most of the resort. The resort's own report can differ.

### Example Scenario

**Given:** the gauge reads 10.0" at 4pm, 10.1" at 5pm, 10.3" at 6pm, all at 28°F.

**Since 4pm at 6pm:** 0.3" of water at 10 to 1 = **3" of new snow**, whatever the depth sensor reads.

## API Endpoints

### `/weather/history`

**Query parameters:**
- `station_id`: Station to query (default: "snotel-791")
- `hours`: Hours of history (default: 24)

**Response:** Deduplicates by `measured_at`; each record carries its hour's new snow and
rain and the totals since 4pm

```json
{
  "station_id": "snotel-791",
  "measured_at": "2026-01-08 10:00",
  "snow_depth_inches": 60.0,
  "temperature_f": 25.5,
  "hour_snow_inches": 1.0,
  "hour_rain_inches": 0.0,
  "snow_accum_inches": 4.0,
  "rain_accum_inches": 0.0
}
```

### `/weather/current`

Returns latest measurement with calculated accumulation since 4pm.

### `/weather/{station_id}`

Returns latest measurement for specific station with accumulation.

## Database Schema

```sql
CREATE TABLE weather_data (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station_id TEXT NOT NULL,
    station_name TEXT,
    station_elevation INTEGER,
    station_type TEXT,  -- 'base' or 'summit'
    temperature_f REAL,
    snow_depth_inches REAL,
    total_precip_inches REAL,
    measured_at DATETIME NOT NULL,  -- When SNOTEL measured
    recorded_at DATETIME NOT NULL   -- When we saved it
);

CREATE INDEX idx_weather_station_measured
ON weather_data(station_id, measured_at);
```

**Note:** `measured_at` uses space-separated format (`2026-01-08 10:00`), not ISO format with 'T'.

## Historical Bug Fix (2026-01-09)

### Problem

Weather charts showed **zeros after 4pm** instead of continuing to show accumulation.

### Root Cause

1. **Pre-calculated accumulations stored in DB** instead of raw data
2. **4pm baseline logic failed** when switching from "yesterday 4pm" to "today 4pm"
3. **Timestamp format mismatch**: API used `.isoformat()` (with 'T'), database used space separator

### Solution

1. Modified `poll_weather.py` to save only raw SNOTEL data
2. Modified API endpoints to calculate accumulation on-the-fly
3. Fixed timestamp format: `.isoformat()` → `.strftime('%Y-%m-%d %H:%M:%S')`

### Test Results

```
Jan 8 10:00 test:
  Snow depth: 60.0 inches
  Accumulation: 4.0 inches (60" - 56" from Jan 7 4pm)
  ✓ SUCCESS
```

## SNOTEL Data Characteristics

### Update Frequency

- **SNOTEL reports**: Hourly measurements
- **API lag**: 1-3 hours typical, sometimes longer
- **Our polling**: Every 15 minutes
- **Deduplication**: Query groups by `measured_at` to handle duplicate polls

### Station Configuration

```python
WEATHER_STATIONS = [
    {
        "id": "snotel-791",
        "name": "SNOTEL 791 - Stevens Pass",
        "triplet": "791:WA:SNTL",
        "elevation": 3940,
        "type": "base"
    }
]
```

## 4pm Reset Rationale

**Why 4pm?**
- Ski industry standard for "overnight accumulation"
- Matches ski resort snow report timing
- Useful for planning next-day ski trips

**Alternative baselines** could be implemented:
- Midnight (calendar day)
- Custom time windows
- Last 24 hours (rolling)

All possible by changing API calculation logic without touching database.

## Monitoring

### Data Quality Checks

```bash
# Check for duplicate measurements
sqlite3 traffic.db "
SELECT measured_at, COUNT(*)
FROM weather_data
WHERE station_id='snotel-791'
GROUP BY measured_at
HAVING COUNT(*) > 1
"

# Check for data gaps
sqlite3 traffic.db "
SELECT
  measured_at,
  LEAD(measured_at) OVER (ORDER BY measured_at) as next_time,
  (strftime('%s', LEAD(measured_at) OVER (ORDER BY measured_at)) -
   strftime('%s', measured_at)) / 3600.0 as hours_gap
FROM weather_data
WHERE station_id='snotel-791'
  AND hours_gap > 2
"
```

### API Performance

Typical accumulation calculation:
- Database query: ~5ms
- Calculation: <1ms
- Total per request: <10ms

Optimization only needed if serving >100 req/sec.

## Future Enhancements

### Potential Additions

1. **Multiple stations**: Summit measurements (when API access established)
2. **Weather trends**: Rising/falling temperature, precipitation rate
3. **Density tracking**: Better rain/snow separation
4. **Data validation**: Flag anomalies (sudden depth decreases, etc.)

### Database Optimizations

If performance becomes an issue:
- Materialized view for daily 4pm baselines
- Caching layer (Redis) for recent calculations
- Pre-calculate for common time windows (24h, 7d)

All possible without changing core architecture of storing raw data.
