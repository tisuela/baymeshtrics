// The complete, fixed set of PromQL this site can run. Nothing from the
// request ever reaches a query except the range key, which picks one of the
// RANGES below; there is no way for a visitor to run their own PromQL.
//
// Every query is either an aggregate (count/sum) or a metric whose labels are
// on PUBLIC_LABELS. Per-gateway series (gateway / node_id labels) are only
// ever read inside count(), so no node identifiers leave AMP.

export const JOB = 'job="baymesh-poller"';

export type RangeKey = "7d" | "30d" | "90d" | "365d";

export interface RangeSpec {
  seconds: number;
  step: number; // query_range resolution, seconds
}

export const RANGES: Record<RangeKey, RangeSpec> = {
  "7d": { seconds: 7 * 86400, step: 15 * 60 },
  "30d": { seconds: 30 * 86400, step: 3600 },
  "90d": { seconds: 90 * 86400, step: 2 * 3600 },
  "365d": { seconds: 365 * 86400, step: 6 * 3600 },
};

export const DEFAULT_RANGE: RangeKey = "30d";

export function isRangeKey(v: unknown): v is RangeKey {
  return typeof v === "string" && Object.prototype.hasOwnProperty.call(RANGES, v);
}

// Labels allowed in API output. Anything else (gateway, node_id, endpoint,
// instance, __name__, job…) is stripped before the response is built.
export const PUBLIC_LABELS = ["window", "type", "quantile", "minor", "rank", "basis"] as const;

// The poller writes every 15 min (fast tier) or hourly; PromQL only looks
// back 5 min, so every raw selector is wrapped in last_over_time over at
// least one write interval (and at least one step, so coarse steps don't
// skip samples).
const FAST_S = 20 * 60;
const SLOW_S = 75 * 60;
const GATEWAY_S = 45 * 60;
const RULE_S = 10 * 60; // recording rules evaluate every 5 min

function lb(minSeconds: number, step: number): string {
  return `${Math.max(minSeconds, step)}s`;
}

// 0 when the poller wrote data but no gateway matched; nothing (a gap, not a
// false zero) before collection began or during poller outages.
function zeroIfPolled(step: number): string {
  return `sum(0 * last_over_time(baymesh_gateways_tracked{${JOB}}[${lb(FAST_S, step)}]))`;
}

function age(step: number): string {
  return `(time() - last_over_time(baymesh_gateway_last_seen_timestamp_seconds{${JOB}}[${lb(GATEWAY_S, step)}]))`;
}

export interface SeriesQuery {
  id: string;
  expr: string;
}

export interface ChartDef {
  id: string;
  queries: SeriesQuery[];
}

export function chartQueries(range: RangeKey): ChartDef[] {
  const { step } = RANGES[range];
  const fast = lb(FAST_S, step);
  const slow = lb(SLOW_S, step);
  const rule = lb(RULE_S, step);
  return [
    {
      id: "gatewaysPerPacket",
      queries: [
        { id: "1h", expr: `last_over_time(baymesh_avg_gateways_per_packet{${JOB},window="1h"}[${fast}])` },
        { id: "1d", expr: `last_over_time(baymesh_avg_gateways_per_packet{${JOB},window="1d"}[${slow}])` },
      ],
    },
    {
      id: "volumeRatio",
      queries: [{ id: "ratio", expr: `last_over_time(baymesh:packets_last_hour:ratio_to_median_7d[${rule}])` }],
    },
    {
      id: "degree",
      queries: [{ id: "degree", expr: `last_over_time(baymesh_node_degree{${JOB}}[${slow}])` }],
    },
    {
      id: "graphSize",
      queries: [
        { id: "edges", expr: `last_over_time(baymesh_edges{${JOB}}[${slow}])` },
        { id: "nodes", expr: `last_over_time(baymesh_edge_nodes{${JOB}}[${slow}])` },
      ],
    },
    {
      id: "firmware",
      queries: [
        { id: "minor", expr: `last_over_time(baymesh_gateway_firmware_minor_nodes{${JOB},minor!="unknown"}[${slow}])` },
      ],
    },
    {
      id: "talkers",
      queries: [{ id: "share", expr: `last_over_time(baymesh_talker_share{${JOB},basis="observations"}[${slow}])` }],
    },
    {
      id: "silentGateways",
      queries: [
        { id: "48h-7d", expr: `count((${age(step)} > 172800) < 604800) or ${zeroIfPolled(step)}` },
        { id: "48h+", expr: `count(${age(step)} > 172800) or ${zeroIfPolled(step)}` },
      ],
    },
  ];
}

// Instant queries for the headline tiles. Lookbacks are the base write
// intervals (no step).
export function statQueries(): SeriesQuery[] {
  const fast = `${FAST_S}s`;
  const slow = `${SLOW_S}s`;
  return [
    { id: "gatewaysPerPacket1h", expr: `last_over_time(baymesh_avg_gateways_per_packet{${JOB},window="1h"}[${fast}])` },
    { id: "volumeRatio", expr: `last_over_time(baymesh:packets_last_hour:ratio_to_median_7d[${RULE_S}s])` },
    { id: "gatewaysTracked", expr: `last_over_time(baymesh_gateways_tracked{${JOB}}[${fast}])` },
    { id: "gatewaysSilent", expr: `count((${age(0)} > 172800) < 604800) or ${zeroIfPolled(0)}` },
    { id: "top10Share", expr: `last_over_time(baymesh_talker_share{${JOB},basis="observations",rank="top10"}[${slow}])` },
    { id: "degreeP50", expr: `last_over_time(baymesh_node_degree{${JOB},type="all",quantile="p50"}[${slow}])` },
    { id: "degreeMax", expr: `last_over_time(baymesh_node_degree{${JOB},type="all",quantile="max"}[${slow}])` },
    {
      id: "firmwareKnown",
      expr: `sum(last_over_time(baymesh_gateway_firmware_minor_nodes{${JOB},minor!="unknown"}[${slow}]))`,
    },
    { id: "firmwareAll", expr: `sum(last_over_time(baymesh_gateway_firmware_minor_nodes{${JOB}}[${slow}]))` },
    {
      id: "pollerOk",
      expr: `sum(last_over_time(baymesh_poller_up{${JOB}}[${slow}])) / count(last_over_time(baymesh_poller_up{${JOB}}[${slow}]))`,
    },
    // Unix time of the newest fast-tier write (subquery at 1m, cheap: 1 series).
    { id: "lastWrite", expr: `max_over_time(timestamp(baymesh_gateways_tracked{${JOB}})[2h:1m])` },
  ];
}
