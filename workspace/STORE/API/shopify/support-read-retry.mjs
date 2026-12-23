// Read-only Shopify recovery. No mutation, alternate credentials, or cached data.
import { setTimeout as delay } from 'node:timers/promises';

export function retryAfterMs(value, now = Date.now()) {
  if (value === null || value === undefined || value === '') return 0;
  const seconds = Number(value);
  if (Number.isFinite(seconds)) return Math.max(0, seconds * 1000);
  const date = Date.parse(value);
  return Number.isFinite(date) ? Math.max(0, date - now) : 0;
}

export async function readGraphql(request, {
  deadline, refreshAuth, now = Date.now, sleep = delay, random = Math.random,
} = {}) {
  const end = Math.min(deadline ?? Infinity, now() + 45000);
  let refreshed = false;
  let code = 'budget_exhausted';
  for (let attempt = 1; attempt <= 4; attempt += 1) {
    if (now() >= end) break;
    let wait = 0;
    try {
      const response = await request(Math.max(1, Math.min(10000, end - now())));
      if (response.status === 401 && refreshAuth && !refreshed && attempt < 4) {
        await response.body?.cancel();
        refreshed = true;
        await refreshAuth(Math.max(1, end - now()));
        code = 'auth_refreshed';
        continue;
      } else if ([408, 429, 500, 502, 503, 504].includes(response.status)) {
        code = `http_${response.status}`;
        wait = retryAfterMs(response.headers.get('Retry-After'), now());
        await response.body?.cancel();
      } else {
        if (!response.ok) throw Object.assign(new Error(`Shopify GraphQL HTTP ${response.status}; read unverified`), { permanent: true });
        const payload = await response.json();
        if (!payload.errors?.length) {
          if (!payload.data || typeof payload.data !== 'object') throw Object.assign(new Error('Shopify response data missing'), { permanent: true });
          if (attempt > 1) process.stderr.write(JSON.stringify({ api_recovery: 'shopify_lookup', status: 'recovered', attempts: attempt }) + '\n');
          return payload.data;
        }
        if (!payload.errors.every(e => e.extensions?.code === 'THROTTLED')) {
          throw Object.assign(new Error('Shopify GraphQL rejected query; read unverified'), { permanent: true });
        }
        code = 'graphql_throttled';
        const cost = payload.extensions?.cost;
        const throttle = cost?.throttleStatus;
        if (throttle && Number.isFinite(cost.requestedQueryCost) && Number.isFinite(throttle.currentlyAvailable)) {
          wait = throttle.restoreRate > 0
            ? Math.max(0, (cost.requestedQueryCost - throttle.currentlyAvailable) / throttle.restoreRate * 1000)
            : Infinity;
        }
      }
    } catch (error) {
      const cause = error.cause?.code;
      const transient = ['TimeoutError', 'AbortError'].includes(error.name)
        || ['ECONNRESET', 'ECONNREFUSED', 'ETIMEDOUT', 'EPIPE', 'ENOTFOUND', 'EAI_AGAIN',
            'UND_ERR_CONNECT_TIMEOUT', 'UND_ERR_SOCKET'].includes(cause);
      if (error.permanent || !transient) throw error;
      code = 'connection_error';
    }
    if (attempt === 4) break;
    const backoff = Math.max(2 ** (attempt - 1) * 1000 * (1 + random() * 0.25), wait);
    if (backoff >= end - now()) break; // Never truncate Retry-After and retry early.
    await sleep(backoff);
  }
  throw new Error(`Shopify read recovery exhausted (${code}); search incomplete, retain pending work`);
}
