import { describe, expect, it, vi } from "vitest";
import { AmpClient, AmpError, memoizeCredentials, regionFromEndpoint, splitRange, type PromSample } from "../lib/amp.js";
import { handleMetrics } from "../lib/handler.js";
import { alignRange, buildPayload, publicLabels, toSeries } from "../lib/payload.js";
import { chartQueries, RANGES, statQueries, type RangeKey } from "../lib/queries.js";

const NOW = Date.UTC(2026, 11, 26, 6, 7, 0);
const req = (qs: string, method = "GET") => new Request(`https://x.test/api/metrics${qs}`, { method });

function fakeAmp(opts: { fail?: (expr: string) => boolean } = {}) {
  const calls: string[] = [];
  const range = vi.fn(async (expr: string, start: number, end: number, step: number): Promise<PromSample[]> => {
    calls.push(expr);
    if (opts.fail?.(expr)) throw new AmpError("boom", 503);
    return [
      {
        metric: { __name__: "x", job: "baymesh-poller", type: "all", quantile: "p50", node_id: "123", gateway: "!0000007b" },
        values: [
          [start, "1"],
          [start + step, "NaN"],
          [end, "2.5"],
        ],
      },
    ];
  });
  const instant = vi.fn(async (expr: string): Promise<PromSample[]> => {
    calls.push(expr);
    if (opts.fail?.(expr)) throw new AmpError("boom", 503);
    return [{ metric: { node_id: "123" }, value: [0, "42"] }];
  });
  return { amp: { query: instant, queryRange: range }, calls, range, instant };
}

describe("handler: request validation (AMP untouched)", () => {
  for (const [qs, status] of [
    ["?range=30d&x=1", 400],
    ["?range=30d&range=7d", 400],
    ["?range=1h", 400],
    ["?query=up", 400],
    ["?range=", 400],
  ] as const) {
    it(`${qs} -> ${status}`, async () => {
      const f = fakeAmp();
      const res = await handleMetrics(req(qs), { amp: () => f.amp, now: () => NOW });
      expect(res.status).toBe(status);
      expect(f.calls).toHaveLength(0);
    });
  }

  it("refuses POST", async () => {
    const f = fakeAmp();
    const res = await handleMetrics(req("?range=7d", "POST"), { amp: () => f.amp, now: () => NOW });
    expect(res.status).toBe(405);
    expect(f.calls).toHaveLength(0);
  });
});

describe("handler: responses", () => {
  it("defaults to 30d and sets CDN caching", async () => {
    const f = fakeAmp();
    const res = await handleMetrics(req(""), { amp: () => f.amp, now: () => NOW, log: () => {} });
    expect(res.status).toBe(200);
    expect(res.headers.get("vercel-cdn-cache-control")).toBe("max-age=600, stale-while-revalidate=3600");
    expect(res.headers.get("cache-control")).toBe("public, max-age=60");
    const body = await res.json();
    expect(body.range).toBe("30d");
    expect(body.failed).toEqual([]);
  });

  it("never returns node identifiers or non-public labels", async () => {
    const f = fakeAmp();
    const res = await handleMetrics(req("?range=7d"), { amp: () => f.amp, now: () => NOW });
    const text = await res.text();
    expect(text).not.toMatch(/node_id|gateway"|!0000007b|"123"|__name__|"job"/);
  });

  it("partial failure -> 200 with shorter cache and failed ids", async () => {
    const f = fakeAmp({ fail: (e) => e.includes("baymesh_talker_share") });
    const res = await handleMetrics(req("?range=7d"), { amp: () => f.amp, now: () => NOW, log: () => {} });
    expect(res.status).toBe(200);
    expect(res.headers.get("vercel-cdn-cache-control")).toBe("max-age=120, stale-while-revalidate=600");
    const body = await res.json();
    expect(body.failed).toEqual(["stats.top10Share", "talkers.share"]);
    expect(body.charts.talkers).toEqual([]);
  });

  it("total failure -> 502, not stored by browsers, briefly cached by CDN", async () => {
    const f = fakeAmp({ fail: () => true });
    const res = await handleMetrics(req("?range=7d"), { amp: () => f.amp, now: () => NOW, log: () => {} });
    expect(res.status).toBe(502);
    expect(res.headers.get("cache-control")).toBe("no-store");
    expect(res.headers.get("vercel-cdn-cache-control")).toBe("max-age=60");
    expect(await res.text()).not.toMatch(/boom/); // details stay in logs
  });

  it("missing config -> 502 without leaking the reason", async () => {
    const logs: string[] = [];
    const res = await handleMetrics(req("?range=7d"), {
      amp: () => {
        throw new Error("AMP_ENDPOINT is not set");
      },
      now: () => NOW,
      log: (m) => logs.push(m),
    });
    expect(res.status).toBe(502);
    expect(await res.text()).not.toMatch(/AMP_ENDPOINT/);
    expect(logs.join()).toMatch(/AMP_ENDPOINT/);
  });
});

describe("queries", () => {
  const all = (r: RangeKey) => [...chartQueries(r).flatMap((c) => c.queries), ...statQueries()].map((q) => q.expr);

  it("per-gateway series are only ever counted", () => {
    for (const r of Object.keys(RANGES) as RangeKey[]) {
      for (const e of all(r).filter((x) => x.includes("gateway_last_seen"))) {
        expect(e.startsWith("count(")).toBe(true);
      }
    }
  });

  it("every raw selector is scoped to the poller job and wrapped for staleness", () => {
    for (const r of Object.keys(RANGES) as RangeKey[]) {
      for (const e of all(r)) {
        for (const m of e.matchAll(/baymesh_[a-z_]+\{/g)) {
          const at = m.index!;
          expect(e.slice(at)).toMatch(/^baymesh_[a-z_]+\{job="baymesh-poller"/);
          const before = e.slice(0, at);
          expect(before.endsWith("last_over_time(") || before.endsWith("timestamp(")).toBe(true);
        }
      }
    }
  });

  it("lookbacks are never shorter than the step", () => {
    for (const r of Object.keys(RANGES) as RangeKey[]) {
      const step = RANGES[r].step;
      for (const c of chartQueries(r))
        for (const q of c.queries)
          for (const m of q.expr.matchAll(/\[(\d+)s\]/g)) expect(Number(m[1])).toBeGreaterThanOrEqual(step);
    }
  });

  it("ranges stay under 1500 points", () => {
    for (const { seconds, step } of Object.values(RANGES)) expect(seconds / step).toBeLessThanOrEqual(1500);
  });
});

describe("payload shaping", () => {
  it("every range starts and ends on a multiple of its step (AMP snaps to that grid)", () => {
    const now = 1798265220;
    for (const r of Object.keys(RANGES) as RangeKey[]) {
      const { start, end, step } = alignRange(now, r);
      expect(now - end).toBeLessThan(step);
      expect(end % step).toBe(0);
      expect(start % step).toBe(0);
      for (const [s, e] of splitRange(start, end, step)) expect([s % step, e % step]).toEqual([0, 0]);
    }
  });

  it("maps samples onto the grid; NaN becomes null", () => {
    const s = toSeries("q", [{ metric: { type: "all", node_id: "9" }, values: [[100, "1"], [200, "NaN"], [400, "3"]] }], 100, 400, 100);
    expect(s[0].values).toEqual([1, null, null, 3]);
    expect(s[0].labels).toEqual({ type: "all" });
  });

  it("publicLabels is an allowlist", () => {
    expect(publicLabels({ minor: "2.7", endpoint: "edges", instance: "x", rank: "top1" })).toEqual({ minor: "2.7", rank: "top1" });
  });

  it("buildPayload runs every query once", async () => {
    const f = fakeAmp();
    const p = await buildPayload(f.amp, "7d", NOW);
    const n = chartQueries("7d").reduce((t, c) => t + c.queries.length, 0);
    expect(f.range).toHaveBeenCalledTimes(n);
    expect(f.instant).toHaveBeenCalledTimes(statQueries().length);
    expect(p.stats.gatewaysTracked).toBe(42);
  });
});

describe("AMP client", () => {
  const endpoint = "https://aps-workspaces.us-west-2.amazonaws.com/workspaces/ws-00000000-0000-4000-8000-000000000000/";
  const creds = async () => ({ accessKeyId: "AKIDEXAMPLE", secretAccessKey: "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", sessionToken: "tok" });

  it("parses the region from the endpoint", () => {
    expect(regionFromEndpoint(endpoint)).toBe("us-west-2");
    expect(() => regionFromEndpoint("https://evil.example/workspaces/ws-1/")).toThrow();
  });

  it("sends a SigV4-signed form POST to the workspace", async () => {
    let seen: { url: string; init: RequestInit } | undefined;
    const fetchImpl = (async (url: URL, init: RequestInit) => {
      seen = { url: String(url), init };
      return new Response(JSON.stringify({ status: "success", data: { resultType: "vector", result: [] } }));
    }) as unknown as typeof fetch;
    const c = new AmpClient({ endpoint, region: "us-west-2", credentials: creds, fetchImpl });
    await c.query('up{job="x"}', 1798265220);
    expect(seen!.url).toBe(`${endpoint}api/v1/query`);
    const h = seen!.init.headers as Record<string, string>;
    expect(h.authorization).toMatch(/^AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE\/\d{8}\/us-west-2\/aps\/aws4_request, SignedHeaders=[^,]*content-type;host;x-amz-content-sha256;x-amz-date;x-amz-security-token/);
    expect(h["x-amz-security-token"]).toBe("tok");
    expect(seen!.init.body).toBe("query=up%7Bjob%3D%22x%22%7D&time=1798265220");
  });

  it("no range asks AMP for more than its 95-day limit, and chunks cover the grid exactly once", () => {
    for (const r of Object.keys(RANGES) as RangeKey[]) {
      const { start, end, step } = alignRange(1798265220, r);
      const points = splitRange(start, end, step).flatMap(([s, e]) => {
        expect(e - s).toBeLessThanOrEqual(95 * 86400);
        return Array.from({ length: (e - s) / step + 1 }, (_, i) => s + i * step);
      });
      expect(points).toEqual(Array.from({ length: (end - start) / step + 1 }, (_, i) => start + i * step));
    }
  });

  it("joins chunks into one series per label set", async () => {
    const fetchImpl = (async (_u: URL, init: RequestInit) => {
      const s = Number(new URLSearchParams(String(init.body)).get("start"));
      const result = ["all", "neighbor"].map((type) => ({ metric: { type }, values: [[s, "1"]] }));
      return new Response(JSON.stringify({ status: "success", data: { result } }));
    }) as unknown as typeof fetch;
    const c = new AmpClient({ endpoint, region: "us-west-2", credentials: creds, fetchImpl });
    const { start, end, step } = alignRange(1798265220, "365d");
    const out = await c.queryRange("up", start, end, step);
    expect(out.map((s) => s.metric.type)).toEqual(["all", "neighbor"]);
    expect(out[0].values!.map(([t]) => t)).toEqual(splitRange(start, end, step).map(([s]) => s));
  });

  it("retries a transient failure once, and never a 4xx", async () => {
    const run = async (first: () => Response) => {
      let n = 0;
      const fetchImpl = (async () =>
        n++ === 0 ? first() : new Response(JSON.stringify({ status: "success", data: { result: [] } }))) as unknown as typeof fetch;
      const c = new AmpClient({ endpoint, region: "us-west-2", credentials: creds, fetchImpl });
      await c.query("up", 1).catch(() => {});
      return n;
    };
    expect(await run(() => new Response("", { status: 503 }))).toBe(2);
    expect(await run(() => { throw new TypeError("fetch failed"); })).toBe(2);
    expect(await run(() => new Response("", { status: 400 }))).toBe(1);
  });

  it("raises on HTTP errors", async () => {
    const fetchImpl = (async () => new Response("denied", { status: 403 })) as unknown as typeof fetch;
    const c = new AmpClient({ endpoint, region: "us-west-2", credentials: creds, fetchImpl });
    await expect(c.query("up", 1)).rejects.toMatchObject({ status: 403 });
  });

  it("memoizes credentials until 5 min before expiry and shares in-flight calls", async () => {
    let t = 0;
    const provider = vi.fn(async () => ({ accessKeyId: "a", secretAccessKey: "b", expiration: new Date(t + 3600_000) }));
    const m = memoizeCredentials(provider, () => t);
    await Promise.all([m(), m(), m()]);
    expect(provider).toHaveBeenCalledTimes(1);
    t = 54 * 60_000;
    await m();
    expect(provider).toHaveBeenCalledTimes(1);
    t = 56 * 60_000;
    await m();
    expect(provider).toHaveBeenCalledTimes(2);
  });
});
