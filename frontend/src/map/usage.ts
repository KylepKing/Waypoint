// Counts the map's requests to CARTO and reports them to our API in batches, which keeps the
// monthly count behind the internal cap (backend/api/map.py). Every request to CARTO's host is
// counted, cached or not, so the count errs high, never low.

const METERED_HOST = "basemaps.cartocdn.com"; // also matches tiles.basemaps.cartocdn.com
const FLUSH_MS = 10_000;
const MAX_REPORT = 2000; // the API refuses bigger reports

let pending = 0;
let timer: number | undefined;

/** True when this URL is a request CARTO bills (any of its basemap hosts). */
export function isMetered(url: string): boolean {
  try {
    return new URL(url).hostname.endsWith(METERED_HOST);
  } catch {
    return false;
  }
}

/** For MapLibre's transformRequest: note the request, change nothing. */
export function countRequest(url: string): void {
  if (!isMetered(url)) return;
  pending += 1;
  timer ??= window.setTimeout(flush, FLUSH_MS);
}

export function flush(): void {
  window.clearTimeout(timer);
  timer = undefined;
  while (pending > 0) {
    const requests = Math.min(pending, MAX_REPORT);
    pending -= requests;
    // keepalive: the report still goes out when the page is closing.
    void fetch("/api/map/usage", {
      method: "POST",
      keepalive: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ provider: "carto", requests }),
    }).catch(() => undefined);
  }
}

window.addEventListener("pagehide", flush);

/** Whether this month still has room for CARTO requests. Unknown (API unreachable) counts as no,
 * so the cap holds even when the count can't be read. */
export async function cartoAllowed(): Promise<boolean> {
  try {
    const response = await fetch("/api/map/allowance?provider=carto");
    if (!response.ok) return false;
    return ((await response.json()) as { allowed: boolean }).allowed;
  } catch {
    return false;
  }
}
