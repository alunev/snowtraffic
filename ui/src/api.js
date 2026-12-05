// Every API call goes through fetchJson. A 429 (the per-address limit on the history
// endpoints) or a 503 (the database briefly unreadable) is waited out and retried, so a
// busy moment does not replace the page with an error.

export const API_BASE_URL = '/api'

const RETRY_STATUSES = new Set([429, 503])
const MAX_RETRIES = 3
const MAX_WAIT_MS = 30000

export class HttpError extends Error {
  constructor(status, path) {
    super(`HTTP ${status} from ${path}`)
    this.status = status
  }
}

// Milliseconds to wait before retry number `attempt` (0-based): the server's Retry-After in
// seconds when it sent one, else 2 s, 4 s, 8 s; never more than MAX_WAIT_MS.
export function retryDelayMs(retryAfter, attempt) {
  const seconds = Number(retryAfter)
  const ms = retryAfter != null && retryAfter !== '' && Number.isFinite(seconds) && seconds >= 0
    ? seconds * 1000
    : 2000 * 2 ** attempt
  return Math.min(ms, MAX_WAIT_MS)
}

const wait = ms => new Promise(resolve => setTimeout(resolve, ms))

export async function fetchJson(path, { fetchImpl = fetch, sleep = wait } = {}) {
  for (let attempt = 0; ; attempt++) {
    const response = await fetchImpl(`${API_BASE_URL}${path}`)
    if (response.ok) return response.json()
    if (!RETRY_STATUSES.has(response.status) || attempt >= MAX_RETRIES) {
      throw new HttpError(response.status, path)
    }
    await sleep(retryDelayMs(response.headers.get('Retry-After'), attempt))
  }
}
