// Minimal SigV4-signed client for AMP's Prometheus query API.
import { Sha256 } from "@aws-crypto/sha256-js";
import { SignatureV4 } from "@smithy/signature-v4";

export interface Credentials {
  accessKeyId: string;
  secretAccessKey: string;
  sessionToken?: string;
  expiration?: Date;
}
export type CredentialProvider = () => Promise<Credentials>;

export interface PromSample {
  metric: Record<string, string>;
  value?: [number, string];
  values?: [number, string][];
}

export class AmpError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

export interface AmpClientOptions {
  endpoint: string; // https://aps-workspaces.<region>.amazonaws.com/workspaces/<id>/
  region: string;
  credentials: CredentialProvider;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
}

export function regionFromEndpoint(endpoint: string): string {
  const m = /^https:\/\/aps-workspaces\.([a-z0-9-]+)\.amazonaws\.com\/workspaces\/ws-[0-9a-f-]+\/?$/.exec(endpoint);
  if (!m) throw new Error("AMP_ENDPOINT must look like https://aps-workspaces.<region>.amazonaws.com/workspaces/ws-…/");
  return m[1];
}

const MAX_QUERY_SECONDS = 90 * 86400;

export function splitRange(start: number, end: number, step: number): [number, number][] {
  const span = Math.floor(MAX_QUERY_SECONDS / step) * step;
  const out: [number, number][] = [];
  // Next chunk starts one step after the last one ended: no gap, no overlap.
  for (let s = start; s <= end; s += span + step) out.push([s, Math.min(s + span, end)]);
  return out;
}

// Worth one more try: a network drop, throttling, or a server error.
function transient(e: unknown): boolean {
  return !(e instanceof AmpError) || e.status === 429 || e.status >= 500;
}

export class AmpClient {
  private readonly url: URL;
  private readonly signer: SignatureV4;
  private readonly fetchImpl: typeof fetch;
  private readonly timeoutMs: number;

  constructor(opts: AmpClientOptions) {
    this.url = new URL(opts.endpoint.endsWith("/") ? opts.endpoint : `${opts.endpoint}/`);
    this.signer = new SignatureV4({
      service: "aps",
      region: opts.region,
      credentials: opts.credentials,
      sha256: Sha256,
    });
    this.fetchImpl = opts.fetchImpl ?? fetch;
    this.timeoutMs = opts.timeoutMs ?? 10_000;
  }

  async query(expr: string, time: number): Promise<PromSample[]> {
    return this.call("api/v1/query", { query: expr, time: String(time) });
  }

  // AMP rejects a query_range longer than 95 days, so longer ranges are split
  // into chunks on the same step grid and joined per series.
  async queryRange(expr: string, start: number, end: number, step: number): Promise<PromSample[]> {
    const chunks = await Promise.all(
      splitRange(start, end, step).map(([s, e]) =>
        this.call("api/v1/query_range", { query: expr, start: String(s), end: String(e), step: String(step) }),
      ),
    );
    if (chunks.length === 1) return chunks[0];
    const merged = new Map<string, PromSample>();
    for (const sample of chunks.flat()) {
      const key = JSON.stringify(Object.entries(sample.metric).sort(([a], [b]) => (a < b ? -1 : 1)));
      const seen = merged.get(key);
      if (seen) seen.values!.push(...(sample.values ?? []));
      else merged.set(key, { metric: sample.metric, values: [...(sample.values ?? [])] });
    }
    return [...merged.values()];
  }

  // POST with a form body: the body is hashed as-is, so there's no
  // query-string canonicalisation to get wrong.
  private async call(apiPath: string, params: Record<string, string>): Promise<PromSample[]> {
    try {
      return await this.callOnce(apiPath, params);
    } catch (e) {
      if (!transient(e)) throw e;
      await new Promise((r) => setTimeout(r, 200 + Math.random() * 300));
      return this.callOnce(apiPath, params);
    }
  }

  private async callOnce(apiPath: string, params: Record<string, string>): Promise<PromSample[]> {
    const target = new URL(apiPath, this.url);
    const body = new URLSearchParams(params).toString();
    const signed = await this.signer.sign({
      method: "POST",
      protocol: "https:",
      hostname: target.hostname,
      path: target.pathname,
      query: {},
      headers: {
        host: target.hostname,
        "content-type": "application/x-www-form-urlencoded",
      },
      body,
    });
    const headers = { ...signed.headers };
    delete headers.host; // fetch sets it
    const res = await this.fetchImpl(target, {
      method: "POST",
      headers,
      body,
      signal: AbortSignal.timeout(this.timeoutMs),
    });
    const text = await res.text();
    if (!res.ok) throw new AmpError(`AMP ${apiPath} HTTP ${res.status}: ${text.slice(0, 300)}`, res.status);
    const json = JSON.parse(text) as { status: string; data?: { result: PromSample[] }; error?: string };
    if (json.status !== "success" || !json.data) throw new AmpError(`AMP ${apiPath}: ${json.error ?? "bad response"}`, 502);
    return json.data.result;
  }
}

// Wrap a provider so warm invocations reuse credentials until 5 min before
// they expire (one STS call per hour instead of one per request).
export function memoizeCredentials(provider: CredentialProvider, now: () => number = Date.now): CredentialProvider {
  let cached: Credentials | undefined;
  let inflight: Promise<Credentials> | undefined;
  return async () => {
    if (cached && (!cached.expiration || cached.expiration.getTime() - now() > 5 * 60_000)) return cached;
    inflight ??= provider().then(
      (c) => {
        cached = c;
        inflight = undefined;
        return c;
      },
      (e) => {
        inflight = undefined;
        throw e;
      },
    );
    return inflight;
  };
}
