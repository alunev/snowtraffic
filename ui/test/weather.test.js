// The Snow Report's rows and stats are on SNOTEL measurement time (UTC-8), not poll time.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { measuredTimeMs, chartRows, weatherStats, formatAsOf, tempDomain, formatDegrees } from '../src/weather.js'

const HOUR = 3600 * 1000

test('measured_at is read as station time, UTC-8, in each stored shape', () => {
  assert.equal(measuredTimeMs('2026-12-04 22:00'), Date.parse('2026-12-05T06:00:00Z'))
  assert.equal(measuredTimeMs('2026-12-04 22:00:00'), Date.parse('2026-12-05T06:00:00Z'))
  assert.equal(measuredTimeMs('2026-12-04T22:00'), Date.parse('2026-12-05T06:00:00Z'))
  assert.equal(measuredTimeMs('2026-01-04'), Date.parse('2026-01-04T08:00:00Z'))
  assert.ok(Number.isNaN(measuredTimeMs('yesterday')))
  assert.ok(Number.isNaN(measuredTimeMs(null)))
})

function row(measured_at, recorded_at, extra = {}) {
  return { station_type: 'base', measured_at, recorded_at, temperature_f: 30,
           snow_depth_inches: 40, snow_accum_inches: 0, rain_accum_inches: 0,
           hour_snow_inches: 0, hour_rain_inches: 0, ...extra }
}

test('chart points sit at the measured hour, not at the poll', () => {
  // Measured 20:00 PST but polled two hours later (22:15 PST = 06:15 UTC)
  const rows = chartRows([row('2026-12-04 20:00', '2026-12-05T06:15:00')], 24,
                         Date.parse('2026-12-05T06:15:00Z'))
  assert.equal(rows[0].timestamp, Date.parse('2026-12-05T04:00:00Z'))
})

test('the chart shows only its own range of the week the page fetches', () => {
  const now = Date.parse('2026-12-05T08:00:00Z') // 00:00 PST
  const data = [row('2026-12-03 23:00', '2026-12-04T07:15:00'),
                row('2026-12-04 01:00', '2026-12-04T09:15:00')]
  assert.deepEqual(chartRows(data, 24, now).map(r => r.timestamp), [measuredTimeMs('2026-12-04 01:00')])
  assert.equal(chartRows(data, 168, now).length, 2)
})

test('the 24h stat counts what was measured in the last 24 h, whenever it was polled', () => {
  const now = Date.parse('2026-12-05T08:00:00Z') // 00:00 PST
  const data = [
    // measured 25 h ago, polled 23 h ago: outside the last 24 h
    row('2026-12-03 23:00', '2026-12-04T09:00:00', { hour_snow_inches: 9 }),
    row('2026-12-04 10:00', '2026-12-04T18:10:00', { hour_snow_inches: 2 })
  ]
  assert.equal(weatherStats(data, now).last24h, 2)
  assert.equal(weatherStats(data, now).last3d, 11)
})

test('a reading missing from the newest hour comes from the newest hour that has it', () => {
  const now = Date.parse('2026-12-05T08:00:00Z')
  const data = [
    row('2026-12-04 21:00', '2026-12-05T05:15:00',
        { snow_depth_inches: 41, hour_snow_inches: 3, hour_rain_inches: 0.1 }),
    row('2026-12-04 22:00', '2026-12-05T06:15:00',
        { temperature_f: 29.5, snow_depth_inches: null, hour_snow_inches: null, hour_rain_inches: null })
  ]
  const stats = weatherStats(data, now)
  assert.equal(stats.currentDepth, 41)
  assert.equal(stats.since4pm, 3)
  assert.equal(stats.rainSince4pm, 0.1)
  assert.equal(stats.currentTemp, 29.5)
})

test('the since-4pm values never come from before the current 4 pm', () => {
  const now = Date.parse('2026-12-05T04:00:00Z') // 20:00 PST on 12-04
  const data = [
    // yesterday evening's snow and rain
    row('2026-12-03 21:00', '2026-12-04T05:15:00', { hour_snow_inches: 3, hour_rain_inches: 0.1 }),
    // today since 4 pm: none, or no gauge reading
    row('2026-12-04 17:00', '2026-12-05T01:15:00'),
    row('2026-12-04 20:00', '2026-12-05T04:15:00', { hour_snow_inches: null, hour_rain_inches: null })
  ]
  const stats = weatherStats(data, now)
  assert.equal(stats.since4pm, 0)
  assert.equal(stats.rainSince4pm, 0)
})

test('after midnight the since-4pm values count from yesterday 4 pm', () => {
  const now = Date.parse('2026-12-05T10:00:00Z') // 02:00 PST on 12-05
  const data = [
    row('2026-12-04 15:00', '2026-12-04T23:15:00', { hour_snow_inches: 7 }),
    row('2026-12-04 23:00', '2026-12-05T07:15:00', { hour_snow_inches: 2 }),
    row('2026-12-05 02:00', '2026-12-05T10:15:00', { hour_snow_inches: null })
  ]
  assert.equal(weatherStats(data, now).since4pm, 2)
  assert.equal(weatherStats([data[0], data[2]], now).since4pm, 0)
})

test('the current depth and temperature carry the Pacific time they were measured', () => {
  const now = Date.parse('2026-12-05T08:00:00Z') // 00:00 PST on 12-05
  // the newest hour has the temperature but not the depth: the label is the depth's older hour
  const data = [
    row('2026-12-04 21:00', '2026-12-05T05:15:00', { snow_depth_inches: 41 }),
    row('2026-12-04 22:00', '2026-12-05T06:15:00', { snow_depth_inches: null })
  ]
  assert.equal(weatherStats(data, now).currentAsOf, 'Dec 4, 9:00 PM PST')
  assert.equal(weatherStats(data, Date.parse('2026-12-05T07:00:00Z')).currentAsOf, '9:00 PM PST')
})

test('the as-of time is Pacific clock time, daylight time in summer', () => {
  // measured_at is UTC-8 all year: 13:00 station time on a July day is 2:00 PM PDT
  const ms = measuredTimeMs('2026-07-01 13:00')
  assert.equal(formatAsOf(ms, ms), '2:00 PM PDT')
  assert.equal(formatAsOf(NaN, ms), null)
})

test('no rows inside a window is 0, not -Infinity', () => {
  const stats = weatherStats([row('2026-11-01 10:00', '2026-11-01T18:00:00')],
                             Date.parse('2026-12-05T08:00:00Z'))
  assert.equal(stats.last24h, 0)
})

test('the temperature axis is whole degrees', () => {
  const [low, high] = tempDomain
  assert.equal(low(35.999997), 30)
  assert.equal(high(30.000003), 36)
  assert.equal(formatDegrees(30.999997), '31')
  assert.equal(formatDegrees(-0.4), '0')
})

// A week of hourly rows, 2026-12-21 05:00 to 2026-12-28 04:00 station time, in which three
// separate evenings (12-22, 12-24, 12-26) each gain 4 in of snow, 1 in an hour from 17:00.
// Each row carries what the API sends: the hour's own snow and the running since-4pm total.
const WEEK_END = Date.parse('2026-12-28T12:00:00Z') // 04:00 PST on 12-28
function snowWeek() {
  const rows = []
  let since4pm = 0
  for (let t = WEEK_END - 167 * HOUR; t <= WEEK_END; t += HOUR) {
    const station = new Date(t - 8 * HOUR).toISOString() // station clock, UTC-8
    const measured = `${station.slice(0, 10)} ${station.slice(11, 16)}`
    const hour = Number(station.slice(11, 13))
    const day = station.slice(8, 10)
    if (hour === 16) since4pm = 0
    const snow = ['22', '24', '26'].includes(day) && hour >= 17 && hour <= 20 ? 1 : 0
    since4pm += snow
    rows.push(row(measured, station.slice(0, 19), {
      snow_accum_inches: since4pm, rain_accum_inches: 0, hour_snow_inches: snow, hour_rain_inches: 0
    }))
  }
  return rows
}

test('the 7d figure is the sum of the week, not its biggest day', () => {
  const stats = weatherStats(snowWeek(), WEEK_END)
  assert.equal(stats.last7d, 12)
  assert.equal(stats.last3d, 4)
})

test('since 4 pm <= 24h <= 3d <= 7d at every hour of the week', () => {
  const week = snowWeek()
  for (let now = WEEK_END - 160 * HOUR; now <= WEEK_END; now += HOUR / 2) {
    const s = weatherStats(week.filter(r => measuredTimeMs(r.measured_at) <= now), now)
    assert.ok(s.since4pm <= s.last24h && s.last24h <= s.last3d && s.last3d <= s.last7d,
              `${new Date(now).toISOString()}: ${JSON.stringify(s)}`)
  }
  // on the evening of a snow day: 4 since 4 pm, and the 3d and 7d hold the earlier days
  const s = weatherStats(week, Date.parse('2026-12-27T05:00:00Z')) // 21:00 PST on 12-26
  assert.deepEqual([s.since4pm, s.last24h, s.last3d, s.last7d], [4, 4, 8, 12])
})
