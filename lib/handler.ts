import { buildPayload } from "./payload.js";
import { chartQueries, DEFAULT_RANGE, isRangeKey, statQueries } from "./queries.js";
import type { AmpClient } from "./amp.js";

export interface HandlerDeps {
  amp: () => Pick<AmpClient, "query" | "queryRange">;
  now?: () => number;
  log?: (msg: string) => void;
}

// Cache policy: Vercel's CDN keeps a response 10 min and serves it stale for
// up to an hour while one background request refreshes it, so AMP sees at
// most ~6 refreshes/hour per range however much traffic arrives. Browsers
// keep it 1 min. Errors are cached briefly so a failure can't turn traffic
// into a query storm.
const OK_CDN = "max-age=600, stale-while-revalidate=3600";
const PARTIAL_CDN = "max-age=120, stale-while-revalidate=600";
const ERROR_CDN = "max-age=60";

function json(body: unknown, status: number, cdn: string, browser = "public, max-age=60"): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": browser,
      "vercel-cdn-cache-control": cdn,
      "x-content-type-options": "nosniff",
    },
  });
}

export async function handleMetrics(request: Request, deps: HandlerDeps): Promise<Response> {
  if (request.method !== "GET" && request.method !== "HEAD") {
    return new Response("method not allowed", { status: 405, headers: { allow: "GET, HEAD" } });
  }
  // Only ?range=<one of RANGES> is accepted. Any other parameter is refused
  // before AMP is touched, so cache-busting query strings cost nothing.
  const params = new URL(request.url).searchParams;
  const keys = [...params.keys()];
  if (keys.some((k) => k !== "range") || params.getAll("range").length > 1) {
    return json({ error: "only ?range= is accepted" }, 400, "max-age=3600");
  }
  const range = params.get("range") ?? DEFAULT_RANGE;
  if (!isRangeKey(range)) {
    return json({ error: "range must be one of 7d, 30d, 90d, 365d" }, 400, "max-age=3600");
  }

  const log = deps.log ?? console.error;
  let payload;
  try {
    payload = await buildPayload(deps.amp(), range, (deps.now ?? Date.now)(), log);
  } catch (e) {
    log(`metrics: ${(e as Error).message}`);
    return json({ error: "metrics backend unavailable" }, 502, ERROR_CDN, "no-store");
  }
  const total = statQueries().length + chartQueries(range).reduce((n, c) => n + c.queries.length, 0);
  if (payload.failed.length >= total) {
    return json({ error: "metrics backend unavailable" }, 502, ERROR_CDN, "no-store");
  }
  return json(payload, 200, payload.failed.length ? PARTIAL_CDN : OK_CDN);
}
