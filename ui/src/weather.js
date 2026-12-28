// The Snow Report's data: rows from /api/weather/history placed on measurement time.
// recorded_at is when our poller ran; measured_at is when SNOTEL measured, which can be an
// hour or more earlier, so the chart and the 24h/3d/7d stats use measured_at.
// New snow and rain come from the API hour by hour (hour_snow_inches, hour_rain_inches: the
// station's precipitation gauge at 10 to 1, see api/main.py); every period sums those hours.

const HOUR_MS = 60 * 60 * 1000

// SNOTEL's measured_at is the station's local standard time, UTC-8 all year.
const STATION_UTC_OFFSET = '-08:00'
const MEASURED_AT = /^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2})(?::(\d{2}))?)?$/

// measured_at ('YYYY-MM-DD HH:MM', with ':SS', or date-only) as epoch ms; NaN if unreadable.
export function measuredTimeMs(measuredAt) {
  const m = MEASURED_AT.exec(measuredAt ?? '')
  if (!m) return NaN
  return Date.parse(`${m[1]}T${m[2] ?? '00:00'}:${m[3] ?? '00'}${STATION_UTC_OFFSET}`)
}

// The chart's points, oldest first: one per measured hour of the base station in the last
// `hours` before nowMs (the page fetches a week even for the 24 h chart, for the stats).
export function chartRows(data, hours, nowMs) {
  return data
    .filter(d => d.station_type === 'base')
    .map(d => ({ d, timestamp: measuredTimeMs(d.measured_at) }))
    .filter(({ timestamp }) => timestamp > nowMs - hours * HOUR_MS)
    .map(({ d, timestamp }) => {
      const date = new Date(timestamp)
      const time = hours <= 24
        ? date.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' })
        : date.toLocaleDateString('en-US', { month: 'short', day: 'numeric', hour: 'numeric' })
      return {
        time,
        temp: d.temperature_f,
        snow: d.snow_accum_inches || 0,
        depth: d.snow_depth_inches,
        timestamp
      }
    })
    .sort((a, b) => a.timestamp - b.timestamp)
}

// The last 4 pm (station time) at or before nowMs, which "since 4pm" counts from.
function lastFourPmMs(nowMs) {
  const stationDate = new Date(nowMs - 8 * HOUR_MS).toISOString().slice(0, 10) // UTC-8
  const fourPm = Date.parse(`${stationDate}T16:00:00${STATION_UTC_OFFSET}`)
  return nowMs >= fourPm ? fourPm : fourPm - 24 * HOUR_MS
}

// When the shown readings were measured, in Pacific time: '9:00 PM PST', with the date
// ('Dec 5, 9:00 PM PST') when that is not today in Pacific time; null if unreadable.
export function formatAsOf(measuredMs, nowMs) {
  if (!Number.isFinite(measuredMs)) return null
  const pacific = { timeZone: 'America/Los_Angeles' }
  const day = ms => new Date(ms).toLocaleDateString('en-US', pacific)
  const time = new Date(measuredMs).toLocaleTimeString('en-US',
    { ...pacific, hour: 'numeric', minute: '2-digit', timeZoneName: 'short' })
  if (day(measuredMs) === day(nowMs)) return time
  const date = new Date(measuredMs).toLocaleDateString('en-US',
    { ...pacific, month: 'short', day: 'numeric' })
  return `${date}, ${time}`
}

// The summary row. Each current value comes from the newest row that has it: a row can lack
// one reading when the station has not reported it for that hour yet.
export function weatherStats(data, nowMs) {
  if (data.length === 0) return null
  const rows = [...data].sort((a, b) => measuredTimeMs(a.measured_at) - measuredTimeMs(b.measured_at))
  const newestWith = key => {
    for (let i = rows.length - 1; i >= 0; i--) {
      if (rows[i][key] != null) return rows[i]
    }
    return null
  }
  // Each period is the sum of its hours, from its start up to nowMs, so the periods nest:
  // since 4 pm <= 24h <= 3d <= 7d.
  const sumSince = (key, startMs) => Math.round(100 * rows
    .filter(d => measuredTimeMs(d.measured_at) > startMs && measuredTimeMs(d.measured_at) <= nowMs)
    .reduce((sum, d) => sum + (d[key] || 0), 0)) / 100
  const fourPmMs = lastFourPmMs(nowMs)
  // The current depth and temperature are as old as the older of their rows: during a
  // station or feed outage these are hours-old numbers, and the label says so.
  const depthRow = newestWith('snow_depth_inches')
  const tempRow = newestWith('temperature_f')
  const currentMs = Math.min(...[depthRow, tempRow].filter(Boolean)
    .map(d => measuredTimeMs(d.measured_at)))
  return {
    since4pm: sumSince('hour_snow_inches', fourPmMs),
    rainSince4pm: sumSince('hour_rain_inches', fourPmMs),
    last24h: sumSince('hour_snow_inches', nowMs - 24 * HOUR_MS),
    last3d: sumSince('hour_snow_inches', nowMs - 72 * HOUR_MS),
    last7d: sumSince('hour_snow_inches', nowMs - 168 * HOUR_MS),
    currentDepth: depthRow?.snow_depth_inches ?? null,
    currentTemp: tempRow?.temperature_f ?? null,
    currentAsOf: formatAsOf(currentMs, nowMs)
  }
}

// The temperature axis: whole degrees, 5 below and above the data. Recharts' own
// 'dataMin - 5' leaves float noise (30.999997) that the axis prints and clips.
export const tempDomain = [min => Math.floor(min - 5), max => Math.ceil(max + 5)]
export const formatDegrees = value => `${Math.round(value)}`
