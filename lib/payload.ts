import type { AmpClient, PromSample } from "./amp.js";
import { chartQueries, PUBLIC_LABELS, RANGES, statQueries, type RangeKey } from "./queries.js";

export interface SeriesOut {
  query: string;
  labels: Record<string, string>;
  values: (number | null)[]; // aligned to start + i*step
}

export interface Payload {
  range: RangeKey;
  start: number;
  end: number;
  step: number;
  generatedAt: number;
  stats: Record<string, number | null>;
  charts: Record<string, SeriesOut[]>;
  failed: string[]; // ids of queries that errored (details stay in server logs)
}

const MAX_SERIES_PER_QUERY = 40;

export function publicLabels(metric: Record<string, string>): Record<string, string> {
  const out: Record<string, string> = {};
  for (const k of PUBLIC_LABELS) if (metric[k] !== undefined) out[k] = metric[k];
  return out;
}

function num(s: string): number | null {
  const v = Number(s);
  return Number.isFinite(v) ? v : null;
}

export function alignRange(nowS: number, range: RangeKey): { start: number; end: number; step: number } {
  const { seconds, step } = RANGES[range];
  // Must sit on multiples of the step: AMP silently snaps query_range times
  // down to that grid, so any other start would mislabel every point.
  const end = Math.floor(nowS / step) * step;
  return { start: end - seconds, end, step };
}

export function toSeries(
  queryId: string,
  samples: PromSample[],
  start: number,
  end: number,
  step: number,
): SeriesOut[] {
  const n = Math.round((end - start) / step) + 1;
  return samples.slice(0, MAX_SERIES_PER_QUERY).map((s) => {
    const values: (number | null)[] = new Array(n).fill(null);
    for (const [t, v] of s.values ?? []) {
      const i = Math.round((t - start) / step);
      if (i >= 0 && i < n) values[i] = num(v);
    }
    return { query: queryId, labels: publicLabels(s.metric), values };
  });
}

export async function buildPayload(
  amp: Pick<AmpClient, "query" | "queryRange">,
  range: RangeKey,
  nowMs: number,
  log: (msg: string) => void = console.error,
): Promise<Payload> {
  const nowS = Math.floor(nowMs / 1000);
  const { start, end, step } = alignRange(nowS, range);
  const failed: string[] = [];

  const charts = chartQueries(range);
  const rangeJobs = charts.flatMap((c) =>
    c.queries.map(async (q) => {
      const id = `${c.id}.${q.id}`;
      try {
        return { chart: c.id, series: toSeries(q.id, await amp.queryRange(q.expr, start, end, step), start, end, step) };
      } catch (e) {
        failed.push(id);
        log(`query ${id} failed: ${(e as Error).message}`);
        return { chart: c.id, series: [] as SeriesOut[] };
      }
    }),
  );
  const statJobs = statQueries().map(async (q) => {
    try {
      const r = await amp.query(q.expr, nowS);
      return [q.id, r.length && r[0].value ? num(r[0].value[1]) : null] as const;
    } catch (e) {
      failed.push(`stats.${q.id}`);
      log(`query stats.${q.id} failed: ${(e as Error).message}`);
      return [q.id, null] as const;
    }
  });

  const [rangeResults, statResults] = await Promise.all([Promise.all(rangeJobs), Promise.all(statJobs)]);
  const chartsOut: Record<string, SeriesOut[]> = {};
  for (const c of charts) chartsOut[c.id] = [];
  for (const r of rangeResults) chartsOut[r.chart].push(...r.series);

  return {
    range,
    start,
    end,
    step,
    generatedAt: nowS,
    stats: Object.fromEntries(statResults),
    charts: chartsOut,
    failed: failed.sort(),
  };
}
