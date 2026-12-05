// fetchJson: a 429 or 503 is waited out and retried; anything else fails at once.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { fetchJson, retryDelayMs, HttpError, latestOnly } from '../src/api.js'

function server(...answers) {
  const calls = []
  const fetchImpl = async url => {
    calls.push(url)
    const [status, body, retryAfter] = answers.shift()
    return {
      ok: status >= 200 && status < 300,
      status,
      headers: { get: name => (name === 'Retry-After' ? retryAfter ?? null : null) },
      json: async () => body
    }
  }
  return { calls, fetchImpl }
}

function recorder() {
  const waits = []
  return { waits, sleep: async ms => { waits.push(ms) } }
}

test('a 429 is waited out for Retry-After seconds, then the data comes back', async () => {
  const { calls, fetchImpl } = server([429, null, '5'], [200, [{ id: 1 }]])
  const { waits, sleep } = recorder()
  assert.deepEqual(await fetchJson('/segments/x?hours=24', { fetchImpl, sleep }), [{ id: 1 }])
  assert.deepEqual(calls, ['/api/segments/x?hours=24', '/api/segments/x?hours=24'])
  assert.deepEqual(waits, [5000])
})

test('a 503 without Retry-After backs off 2 s, 4 s, 8 s, then fails with its status', async () => {
  const { calls, fetchImpl } = server([503], [503], [503], [503])
  const { waits, sleep } = recorder()
  await assert.rejects(fetchJson('/current', { fetchImpl, sleep }),
    err => err instanceof HttpError && err.status === 503)
  assert.equal(calls.length, 4)
  assert.deepEqual(waits, [2000, 4000, 8000])
})

test('any other error status fails at once, with no retry', async () => {
  for (const status of [400, 404, 500]) {
    const { calls, fetchImpl } = server([status])
    const { waits, sleep } = recorder()
    await assert.rejects(fetchJson('/routes', { fetchImpl, sleep }), err => err.status === status)
    assert.equal(calls.length, 1)
    assert.deepEqual(waits, [])
  }
})

test('a long or unreadable Retry-After is capped or ignored', () => {
  assert.equal(retryDelayMs('3600', 0), 30000)
  assert.equal(retryDelayMs('soon', 1), 4000)
  assert.equal(retryDelayMs('-5', 0), 2000)
  assert.equal(retryDelayMs('', 2), 8000)
  assert.equal(retryDelayMs(null, 0), 2000)
  assert.equal(retryDelayMs('0', 0), 0)
})

test('an older request that finishes last is not applied', async () => {
  let release24h
  const answers = {
    '/weather/history?hours=24': new Promise(resolve => { release24h = resolve }),  // retrying after a 429
    '/weather/history?hours=168': Promise.resolve('7 days')
  }
  const fetchLatest = latestOnly(path => answers[path])
  const shown = []
  const first = fetchLatest('/weather/history?hours=24', data => shown.push(data))
  await fetchLatest('/weather/history?hours=168', data => shown.push(data))  // the click on 7 Days
  release24h('24 hours')
  await first
  assert.deepEqual(shown, ['7 days'])
})

test('a single request is applied, and its error reaches the caller', async () => {
  const shown = []
  await latestOnly(async () => 'data')('/x', data => shown.push(data))
  assert.deepEqual(shown, ['data'])
  await assert.rejects(latestOnly(async () => { throw new HttpError(500, '/x') })('/x', () => {}),
                       HttpError)
})
