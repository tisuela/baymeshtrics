import "uplot/dist/uPlot.min.css";
import "./style.css";
import { fmt, renderChart, type ChartSpec, type LineSpec, type Rendered } from "./chart.js";
import type { Payload, SeriesOut } from "../lib/payload.js";

type Range = "7d" | "30d" | "90d" | "365d";
type EdgeType = "all" | "neighbor" | "traceroute";
const RANGES: Range[] = ["7d", "30d", "90d", "365d"];

const state: { range: Range; edge: EdgeType; data?: Payload; charts: Rendered[] } = {
  range: initialRange(),
  edge: "all",
  charts: [],
};

function initialRange(): Range {
  const r = new URLSearchParams(location.search).get("range");
  return (RANGES as string[]).includes(r ?? "") ? (r as Range) : "30d";
}

const $ = (id: string) => document.getElementById(id)!;

function pick(series: SeriesOut[], match: Partial<Record<string, string>> & { query?: string }): SeriesOut | undefined {
  return series.find(
    (s) =>
      (match.query === undefined || s.query === match.query) &&
      Object.entries(match).every(([k, v]) => k === "query" || s.labels[k] === v),
  );
}

function line(s: SeriesOut | undefined, label: string, slot: number, dashed = false): LineSpec[] {
  return s ? [{ label, slot, dashed, values: s.values }] : [];
}

// ---------------------------------------------------------------- tiles
function tiles(p: Payload) {
  const st = p.stats;
  const v = (k: string, f: (n: number) => string, none = "–") => (st[k] == null ? none : f(st[k]!));
  const items: [string, string, string][] = [
    ["Gateways per packet", v("gatewaysPerPacket1h", fmt.dec1), "How many MQTT gateways hear a typical packet (last hour)"],
    [
      "Traffic vs 7-day median",
      v("volumeRatio", fmt.pct),
      "Packets in the last hour against the usual level. Alerts fire below 40% or above 300%",
    ],
    ["MQTT gateways", v("gatewaysTracked", fmt.int), "Seen by Meshview in the last 8 days"],
    ["Gateways quiet 2–7 days", v("gatewaysSilent", fmt.int), "Not heard for 48 hours to 7 days"],
    ["Top-10 senders' share", v("top10Share", fmt.pct1), "Of the last day's packet observations"],
    [
      "Neighbors per node",
      st.degreeP50 == null ? "–" : `${fmt.int(st.degreeP50)} · ${st.degreeMax == null ? "–" : fmt.int(st.degreeMax)}`,
      "Median · busiest node, in the 12-hour edge graph",
    ],
  ];
  const host = $("tiles");
  host.replaceChildren(
    ...items.map(([label, value, note]) => {
      const d = document.createElement("div");
      d.className = "tile";
      for (const [cls, text] of [
        ["label", label],
        ["value", value],
        ["note", note],
      ]) {
        const e = document.createElement("div");
        e.className = cls;
        e.textContent = text;
        d.appendChild(e);
      }
      return d;
    }),
  );
}

// ---------------------------------------------------------------- charts
function firmwareShares(series: SeriesOut[]): LineSpec[] {
  // Fixed entity order: newest release line first, "other" last, so a
  // version keeps its colour as long as the set of lines is stable.
  const key = (m: string) => (m === "other" ? [-1] : m.split(".").map(Number));
  const sorted = [...series].sort((a, b) => {
    const ka = key(a.labels.minor ?? "other");
    const kb = key(b.labels.minor ?? "other");
    for (let i = 0; i < Math.max(ka.length, kb.length); i++) if ((kb[i] ?? 0) !== (ka[i] ?? 0)) return (kb[i] ?? 0) - (ka[i] ?? 0);
    return 0;
  });
  const n = series[0]?.values.length ?? 0;
  const totals = Array.from({ length: n }, (_, i) => series.reduce((t, s) => t + (s.values[i] ?? 0), 0));
  return sorted.slice(0, 6).map((s, j) => ({
    label: s.labels.minor === "other" ? "other" : `v${s.labels.minor}`,
    slot: j + 1,
    values: s.values.map((v, i) => (v == null || !totals[i] ? null : v / totals[i])),
  }));
}

function specs(p: Payload, edge: EdgeType): Record<string, ChartSpec[]> {
  const c = p.charts;
  const edgeLabel = { all: "all edges", neighbor: "neighbor reports", traceroute: "traceroute hops" }[edge];
  const known = p.stats.firmwareKnown;
  const all = p.stats.firmwareAll;
  return {
    "g-eff": [
      {
        title: "Gateways per packet",
        desc: "Observations ÷ packets across the mesh: how many MQTT gateways hear a typical packet. Falling means less redundant uplink coverage. Read it as a trend; a gateway reporting a packet twice counts twice.",
        fmt: fmt.dec1,
        series: [
          ...line(pick(c.gatewaysPerPacket, { query: "1h" }), "Last hour", 1),
          ...line(pick(c.gatewaysPerPacket, { query: "1d" }), "Last day", 2),
        ],
      },
      {
        title: "Traffic vs its 7-day median",
        desc: "Packets in the trailing hour divided by the 7-day median. Meshview already charts raw volume; this is the anomaly signal the alerts use.",
        fmt: fmt.pct,
        series: line(pick(c.volumeRatio, { query: "ratio" }), "Volume ÷ 7-day median", 1),
        thresholds: [
          { value: 0.4, label: "low alert 40%" },
          { value: 3, label: "high alert 300%" },
        ],
        yMin: 0,
      },
    ],
    "g-topo": [
      {
        title: `Neighbors per node: ${edgeLabel}`,
        desc: "Distinct neighbors per node in Meshview's 12-hour edge graph (A→B and B→A count once). Traceroute hops are the closest proxy for the routed backbone.",
        fmt: fmt.int,
        series: (["p50", "p90", "p99", "max"] as const).flatMap((q, i) =>
          line(pick(c.degree, { type: edge, quantile: q }), q === "max" ? "busiest node" : q, i + 1),
        ),
        yMin: 0,
      },
      {
        title: `Graph size: ${edgeLabel}`,
        desc: "Context for the neighbor counts: distinct node pairs and nodes with at least one edge.",
        fmt: fmt.int,
        series: [
          ...line(pick(c.graphSize, { query: "edges", type: edge }), "Node pairs", 1),
          ...line(pick(c.graphSize, { query: "nodes", type: edge }), "Nodes with an edge", 2),
        ],
        yMin: 0,
      },
    ],
    "g-fw": [
      {
        title: "Gateway firmware by release line",
        desc: "Share of MQTT gateways active in the last 7 days on each major.minor line, among those that report a version.",
        note:
          known != null && all != null
            ? `Now based on ${fmt.int(known)} of ${fmt.int(all)} gateways; Meshview has no version for the rest, and almost none for non-gateway nodes.`
            : undefined,
        fmt: fmt.pct1,
        axisFmt: fmt.pct,
        series: firmwareShares(c.firmware),
        yMin: 0,
        yMax: 1,
      },
    ],
    "g-talk": [
      {
        title: "Share of traffic from the busiest senders",
        desc: "Top-N senders' share of the last day's traffic. Solid: share of observations (exact). Dashed: share of packets sent, a lower bound. Rising means a few nodes dominate airtime. See Meshview's top list for who.",
        fmt: fmt.pct1,
        axisFmt: fmt.pct,
        series: (["top1", "top5", "top10"] as const).flatMap((r, i) => [
          ...line(pick(c.talkers, { rank: r, basis: "observations" }), `${r.replace("top", "Top ")} · observations`, i + 1),
          ...line(pick(c.talkers, { rank: r, basis: "packets" }), `${r.replace("top", "Top ")} · packets`, i + 1, true),
        ]),
        yMin: 0,
      },
    ],
    "g-gw": [
      {
        title: "MQTT gateways gone quiet",
        desc: "Count of gateways Meshview hasn't heard from. Gateways drop off the roster after 8 days of silence. Individual gateways are on Meshview, not here.",
        fmt: fmt.int,
        series: [
          ...line(pick(c.silentGateways, { query: "48h-7d" }), "Quiet 2–7 days", 1),
          ...line(pick(c.silentGateways, { query: "48h+" }), "Quiet 2+ days (8-day roster)", 2),
        ],
        yMin: 0,
      },
    ],
  };
}

function renderCharts() {
  const p = state.data;
  if (!p) return;
  const ts = Array.from({ length: Math.round((p.end - p.start) / p.step) + 1 }, (_, i) => p.start + i * p.step);
  state.charts.forEach((c) => c.destroy());
  state.charts = [];
  for (const [gridId, list] of Object.entries(specs(p, state.edge))) {
    const grid = $(gridId);
    grid.replaceChildren();
    for (const spec of list) {
      const slot = document.createElement("div");
      grid.appendChild(slot);
      state.charts.push(renderChart(slot, ts, spec));
    }
  }
}

// ---------------------------------------------------------------- data
async function load(range: Range) {
  state.range = range;
  syncButtons();
  const url = new URL(location.href);
  if (range === "30d") url.searchParams.delete("range");
  else url.searchParams.set("range", range);
  history.replaceState(null, "", url);

  $("asof").textContent = "Loading…";
  const banner = $("banner");
  try {
    const res = await fetch(`/api/metrics?range=${range}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const p = (await res.json()) as Payload;
    if (state.range !== range) return; // a newer click won
    state.data = p;
    const last = p.stats.lastWrite;
    const when = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
    $("asof").textContent =
      (last ? `Latest data ${when.format(new Date(last * 1000))}` : "No recent data") +
      " · refreshed every 15 minutes · source: meshview.bayme.sh";
    banner.hidden = !p.failed.length;
    banner.textContent = p.failed.length ? "Some charts couldn't load this time and are shown empty. Try again in a few minutes." : "";
    tiles(p);
    renderCharts();
  } catch {
    if (state.range !== range) return;
    $("asof").textContent = "";
    banner.hidden = false;
    banner.textContent = "Metrics are unavailable right now. Try again in a few minutes.";
  }
}

function syncButtons() {
  document.querySelectorAll<HTMLButtonElement>(".range button").forEach((b) => {
    b.setAttribute("aria-pressed", String(b.dataset.range === state.range));
  });
  document.querySelectorAll<HTMLButtonElement>("#edge-type button").forEach((b) => {
    b.setAttribute("aria-pressed", String(b.dataset.type === state.edge));
  });
}

document.querySelectorAll<HTMLButtonElement>(".range button").forEach((b) =>
  b.addEventListener("click", () => {
    const r = b.dataset.range as Range;
    if (r !== state.range) void load(r);
  }),
);
document.querySelectorAll<HTMLButtonElement>("#edge-type button").forEach((b) =>
  b.addEventListener("click", () => {
    state.edge = b.dataset.type as EdgeType;
    syncButtons();
    renderCharts();
  }),
);
// Dark mode is a selected palette, not a flip: re-read the CSS tokens.
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => renderCharts());

void load(state.range);
