import "uplot/dist/uPlot.min.css";
import "./style.css";
import { fmt, renderChart, type ChartSpec, type LineSpec, type Rendered } from "./chart.js";
import type { Payload, SeriesOut } from "../lib/payload.js";

type Range = "7d" | "30d" | "90d" | "365d";
type EdgeType = "all" | "neighbor" | "traceroute";
const RANGES: Range[] = ["7d", "30d", "90d", "365d"];

const state: { range: Range; edge: EdgeType; data?: Payload; charts: Map<string, Rendered[]> } = {
  range: initialRange(),
  edge: "all",
  charts: new Map(),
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
  const ratio = st.volumeRatio;
  const level = ratio == null ? "" : ratio < 0.4 ? "Unusually quiet. " : ratio > 3 ? "Unusually busy. " : "Normal. ";
  const items: [string, string, string][] = [
    ["Traffic vs usual", v("volumeRatio", fmt.pct), `${level}Last hour against the 7-day median`],
    ["Top 10 senders", v("top10Share", fmt.pct1), "Their share of the last day's traffic"],
    ["Gateways", v("gatewaysTracked", fmt.int), "Heard from in the last 8 days"],
    ["Gone quiet", v("gatewaysSilent", fmt.int), "Gateways silent for 2 to 7 days"],
    ["Gateways per packet", v("gatewaysPerPacket1h", fmt.dec1), "How many hear a typical packet, last hour"],
    [
      "Neighbors per node",
      v("degreeP50", fmt.int),
      `Median, last 12 hours${st.degreeMax == null ? "" : `. The busiest node has ${fmt.int(st.degreeMax)}`}`,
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
  // Newest release line first, "other" last.
  const key = (m: string) => (m === "other" ? [-1] : m.split(".").map(Number));
  const sorted = [...series].sort((a, b) => {
    const ka = key(a.labels.minor ?? "other");
    const kb = key(b.labels.minor ?? "other");
    for (let i = 0; i < Math.max(ka.length, kb.length); i++) if ((kb[i] ?? 0) !== (ka[i] ?? 0)) return (kb[i] ?? 0) - (ka[i] ?? 0);
    return 0;
  });
  const n = series[0]?.values.length ?? 0;
  const totals = Array.from({ length: n }, (_, i) => series.reduce((t, s) => t + (s.values[i] ?? 0), 0));
  return sorted.slice(0, 6).map((s) => ({
    label: s.labels.minor === "other" ? "other" : `v${s.labels.minor}`,
    slot: firmwareSlot(s.labels.minor),
    values: s.values.map((v, i) => (v == null || !totals[i] ? null : v / totals[i])),
  }));
}

// Colour comes from the version itself, so a new release line never repaints
// the existing ones. Neighbouring minors get neighbouring (validated) slots.
function firmwareSlot(minor: string | undefined): number {
  const n = Number(minor?.split(".")[1]);
  return Number.isInteger(n) ? (n % 8) + 1 : 0;
}

function specs(p: Payload, edge: EdgeType): Record<string, ChartSpec[]> {
  const c = p.charts;
  const known = p.stats.firmwareKnown;
  const all = p.stats.firmwareAll;
  return {
    "g-traffic": [
      {
        title: "Traffic vs usual",
        desc: "Packets in the past hour as a share of the 7-day median. 100% is a typical hour.",
        fmt: fmt.pct,
        series: line(pick(c.volumeRatio, { query: "ratio" }), "Share of usual", 1),
        thresholds: [
          { value: 0.4, label: "unusually quiet below 40%" },
          { value: 3, label: "unusually busy above 300%" },
        ],
        yMin: 0,
        yMaxAtLeast: 1.6,
      },
      {
        title: "Traffic from the busiest senders",
        desc: "Share of the past day's traffic, as heard by gateways. Rising means a few nodes are taking up more of the airtime.",
        fmt: fmt.pct1,
        axisFmt: fmt.pct,
        series: (["top10", "top5", "top1"] as const).flatMap((r, i) =>
          line(pick(c.talkers, { rank: r }), { top10: "Top 10", top5: "Top 5", top1: "Busiest sender" }[r], i + 1),
        ),
        yMin: 0,
      },
    ],
    "g-gw": [
      {
        title: "Gateways per packet",
        desc: "How many gateways hear a typical packet. Falling means less overlap in coverage. Repeat reports count, so read the trend more than the exact number.",
        fmt: fmt.dec1,
        axisFmt: fmt.int,
        series: [
          ...line(pick(c.gatewaysPerPacket, { query: "1h" }), "Past hour", 1),
          ...line(pick(c.gatewaysPerPacket, { query: "1d" }), "Past day", 2),
        ],
        yMin: 0,
      },
      {
        title: "Gateways gone quiet",
        desc: "Gateways Meshview hasn't heard from in at least 2 days. They leave the count after 8 days of silence.",
        fmt: fmt.int,
        series: [
          ...line(pick(c.silentGateways, { query: "48h-7d" }), "Quiet 2 to 7 days", 1),
          ...line(pick(c.silentGateways, { query: "48h+" }), "Quiet 2 to 8 days", 2),
        ],
        yMin: 0,
      },
      {
        title: "Gateway firmware",
        desc:
          "Share of recently active gateways on each release line." +
          (known != null && all != null ? ` Covers the ${fmt.int(known)} of ${fmt.int(all)} gateways that report a version.` : ""),
        fmt: fmt.pct1,
        axisFmt: fmt.pct,
        series: firmwareShares(c.firmware),
        yMin: 0,
        yMax: 1,
        wide: true,
      },
    ],
    "g-topo": [
      {
        title: "Neighbors per node",
        desc: "How many other nodes each node was seen connected to in the past 12 hours.",
        fmt: fmt.int,
        series: (["max", "p99", "p90", "p50"] as const).flatMap((q, i) =>
          line(
            pick(c.degree, { type: edge, quantile: q }),
            { max: "Busiest node", p99: "99th percentile", p90: "90th percentile", p50: "Median" }[q],
            i + 1,
          ),
        ),
        yMin: 0,
      },
      {
        title: "Size of the network",
        desc: "Nodes with at least one known connection, and the number of distinct connections between them.",
        fmt: fmt.int,
        series: [
          ...line(pick(c.graphSize, { query: "edges", type: edge }), "Connections", 1),
          ...line(pick(c.graphSize, { query: "nodes", type: edge }), "Connected nodes", 2),
        ],
        yMin: 0,
      },
    ],
  };
}

const EDGE_GRID = "g-topo";

function renderCharts(gridOnly?: string) {
  const p = state.data;
  if (!p) return;
  const ts = Array.from({ length: Math.round((p.end - p.start) / p.step) + 1 }, (_, i) => p.start + i * p.step);
  for (const [gridId, list] of Object.entries(specs(p, state.edge))) {
    if (gridOnly && gridId !== gridOnly) continue;
    state.charts.get(gridId)?.forEach((c) => c.destroy());
    const grid = $(gridId);
    grid.replaceChildren();
    state.charts.set(
      gridId,
      list.map((spec) => {
        const slot = document.createElement("div");
        if (spec.wide) slot.className = "wide";
        grid.appendChild(slot);
        return renderChart(slot, ts, spec);
      }),
    );
  }
}

// First timestamp with any data, if it falls inside the range (young store).
function historyStart(p: Payload): number | null {
  let first = Infinity;
  for (const s of Object.values(p.charts).flat()) {
    const i = s.values.findIndex((v) => v != null);
    if (i >= 0) first = Math.min(first, i);
  }
  return first > 1 && Number.isFinite(first) ? p.start + first * p.step : null;
}

// ---------------------------------------------------------------- data
async function load(range: Range) {
  state.range = range;
  syncButtons();
  const url = new URL(location.href);
  if (range === "30d") url.searchParams.delete("range");
  else url.searchParams.set("range", range);
  history.replaceState(null, "", url);

  document.body.classList.add("loading");
  const banner = $("banner");
  try {
    const res = await fetch(`/api/metrics?range=${range}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const p = (await res.json()) as Payload;
    if (state.range !== range) return; // a newer click won
    state.data = p;
    const last = p.stats.lastWrite;
    const when = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
    const day = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
    const began = historyStart(p);
    const stale = last != null && p.generatedAt - last > 45 * 60;
    $("asof").textContent = [
      last ? `Updated ${when.format(new Date(last * 1000))}${stale ? " (new data is late)" : ""}` : "No recent data",
      ...(began ? [`history starts ${day.format(new Date(began * 1000))}, so longer ranges are still filling in`] : []),
    ].join(" · ");
    banner.hidden = !p.failed.length;
    banner.textContent = p.failed.length ? "Some charts couldn't load this time and are shown empty. Try again in a few minutes." : "";
    tiles(p);
    renderCharts();
  } catch {
    if (state.range !== range) return;
    if (state.data && state.data.range === range) return; // failed background refresh: keep what's shown
    $("asof").textContent = "";
    banner.hidden = false;
    banner.textContent = "Metrics are unavailable right now. Try again in a few minutes.";
  } finally {
    if (state.range === range) document.body.classList.remove("loading");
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
    renderCharts(EDGE_GRID);
  }),
);
// Dark mode is a selected palette, not a flip: re-read the CSS tokens.
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => renderCharts());

void load(state.range);

// Left open in a tab: pick up new data, but never under someone who is
// hovering a chart or reading a table.
setInterval(() => {
  const busy = document.querySelector("details[open], .plot:hover, .plot:focus");
  if (!document.hidden && !busy) void load(state.range);
}, 15 * 60_000);
