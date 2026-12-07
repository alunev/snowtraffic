// The Snow Report's data: rows from /api/weather/history placed on measurement time.
// recorded_at is when our poller ran; measured_at is when SNOTEL measured, which can be an
// hour or more earlier, so the chart and the 24h/3d/7d stats use measured_at.

// SNOTEL's measured_at is the station's local standard time, UTC-8 all year.
const STATION_UTC_OFFSET = '-08:00'
const MEASURED_AT = /^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2})(?::(\d{2}))?)?$/

// measured_at ('YYYY-MM-DD HH:MM', with ':SS', or date-only) as epoch ms; NaN if unreadable.
export function measuredTimeMs(measuredAt) {
  const m = MEASURED_AT.exec(measuredAt ?? '')
  if (!m) return NaN
  return Date.parse(`${m[1]}T${m[2] ?? '00:00'}:${m[3] ?? '00'}${STATION_UTC_OFFSET}`)
}

// The chart's points, oldest first: one per measured hour of the base station.
export function chartRows(data, hours) {
  return data
    .filter(d => d.station_type === 'base')
    .map(d => ({ d, timestamp: measuredTimeMs(d.measured_at) }))
    .filter(({ timestamp }) => Number.isFinite(timestamp))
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

const HOUR_MS = 60 * 60 * 1000

// The 4 pm (station time) that the snow totals of a row measured at measuredAt count from:
// that day's if the row is from 4 pm on, else the day before's.
function fourPmBaselineMs(measuredAt) {
  const m = MEASURED_AT.exec(measuredAt ?? '')
  if (!m) return NaN
  const fourPm = Date.parse(`${m[1]}T16:00:00${STATION_UTC_OFFSET}`)
  return measuredTimeMs(measuredAt) >= fourPm ? fourPm : fourPm - 24 * HOUR_MS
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
  const newestWith = (key, sinceMs = -Infinity) => {
    for (let i = rows.length - 1; i >= 0; i--) {
      if (measuredTimeMs(rows[i].measured_at) < sinceMs) break
      if (rows[i][key] != null) return rows[i]
    }
    return null
  }
  const mostSnowWithin = hours => Math.max(0, ...rows
    .filter(d => measuredTimeMs(d.measured_at) > nowMs - hours * HOUR_MS)
    .map(d => d.snow_accum_inches || 0))
  // The since-4pm values belong to the newest row's own 4 pm window: a total from before it
  // (yesterday's, while today's baseline is missing or the depth sensor is silent) is not
  // shown as today's.
  const baselineMs = fourPmBaselineMs(rows[rows.length - 1].measured_at)
  const accum = Number.isFinite(baselineMs) ? newestWith('snow_accum_inches', baselineMs) : null
  // The current depth and temperature are as old as the older of their rows: during a
  // station or feed outage these are hours-old numbers, and the label says so.
  const depthRow = newestWith('snow_depth_inches')
  const tempRow = newestWith('temperature_f')
  const currentMs = Math.min(...[depthRow, tempRow].filter(Boolean)
    .map(d => measuredTimeMs(d.measured_at)))
  return {
    since4pm: accum?.snow_accum_inches ?? 0,
    density: accum?.snow_density ?? null,
    rainSince4pm: accum?.rain_accum_inches ?? null,
    last24h: mostSnowWithin(24),
    last3d: mostSnowWithin(72),
    last7d: mostSnowWithin(168),
    currentDepth: depthRow?.snow_depth_inches ?? null,
    currentTemp: tempRow?.temperature_f ?? null,
    currentAsOf: formatAsOf(currentMs, nowMs)
  }
}

// The temperature axis: whole degrees, 5 below and above the data. Recharts' own
// 'dataMin - 5' leaves float noise (30.999997) that the axis prints and clips.
export const tempDomain = [min => Math.floor(min - 5), max => Math.ceil(max + 5)]
export const formatDegrees = value => `${Math.round(value)}`
