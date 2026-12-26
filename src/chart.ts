import uPlot from "uplot";

export type Fmt = (v: number) => string;

export interface LineSpec {
  label: string;
  slot: number; // categorical slot 1–8, fixed per entity
  dashed?: boolean;
  values: (number | null)[];
}

export interface ChartSpec {
  title: string;
  desc: string;
  fmt: Fmt; // tooltip and table
  axisFmt?: Fmt; // y-axis ticks (defaults to fmt)
  series: LineSpec[];
  thresholds?: { value: number; label: string }[];
  yMin?: number;
  yMax?: number;
  emptyText?: string;
  note?: string;
}

export const fmt = {
  pct: (v: number) => `${Math.round(v * 100)}%`,
  pct1: (v: number) => `${(v * 100).toFixed(1)}%`,
  dec1: (v: number) => v.toFixed(1),
  int: (v: number) => Math.round(v).toLocaleString(),
};

function css(name: string): string {
  return getComputedStyle(document.querySelector(".viz-root")!).getPropertyValue(name).trim();
}

const timeFmt = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
});

function el<K extends keyof HTMLElementTagNameMap>(tag: K, cls?: string, text?: string): HTMLElementTagNameMap[K] {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text; // labels are data: never innerHTML
  return e;
}

// Drop the leading stretch where every series is empty (the store is young,
// so a 1-year view would otherwise be 364 days of nothing).
function trim(ts: number[], series: LineSpec[]): { ts: number[]; series: LineSpec[] } | null {
  let first = -1;
  for (let i = 0; i < ts.length && first < 0; i++) if (series.some((s) => s.values[i] != null)) first = i;
  if (first < 0) return null;
  return { ts: ts.slice(first), series: series.map((s) => ({ ...s, values: s.values.slice(first) })) };
}

function tooltipPlugin(spec: ChartSpec, labels: string[]): uPlot.Plugin {
  let tip: HTMLDivElement;
  return {
    hooks: {
      init: (u) => {
        tip = el("div", "tip");
        tip.hidden = true;
        u.over.appendChild(tip);
        u.over.addEventListener("mouseleave", () => (tip.hidden = true));
      },
      setCursor: (u) => {
        const idx = u.cursor.idx;
        if (idx == null || u.cursor.left == null || u.cursor.left < 0) {
          tip.hidden = true;
          return;
        }
        tip.replaceChildren(el("div", "t", timeFmt.format(new Date((u.data[0][idx] as number) * 1000))));
        u.series.forEach((s, si) => {
          if (si === 0 || !s.show) return;
          const v = u.data[si][idx];
          const row = el("div", "row");
          const key = el("span", spec.series[si - 1].dashed ? "key dashed" : "key");
          key.style.borderTopColor = String(s.stroke && typeof s.stroke === "function" ? s.stroke(u, si) : s.stroke);
          row.append(key, el("span", "v", v == null ? "–" : spec.fmt(v)), el("span", "n", labels[si - 1]));
          tip.appendChild(row);
        });
        tip.hidden = false;
        const ow = u.over.clientWidth;
        const left = u.cursor.left;
        const w = tip.offsetWidth;
        tip.style.left = `${left + 14 + w > ow ? Math.max(0, left - w - 14) : left + 14}px`;
        tip.style.top = `${Math.max(0, (u.cursor.top ?? 0) - tip.offsetHeight / 2)}px`;
      },
    },
  };
}

function thresholdPlugin(spec: ChartSpec): uPlot.Plugin {
  return {
    hooks: {
      draw: (u) => {
        if (!spec.thresholds?.length) return;
        const ctx = u.ctx;
        const { left, width } = u.bbox;
        ctx.save();
        ctx.strokeStyle = css("--critical");
        ctx.fillStyle = css("--text-secondary");
        ctx.lineWidth = 1 * devicePixelRatio;
        ctx.setLineDash([4 * devicePixelRatio, 4 * devicePixelRatio]);
        ctx.font = `${11 * devicePixelRatio}px system-ui, sans-serif`;
        ctx.textAlign = "right";
        for (const t of spec.thresholds) {
          const y = Math.round(u.valToPos(t.value, "y", true));
          if (y < u.bbox.top || y > u.bbox.top + u.bbox.height) continue;
          ctx.beginPath();
          ctx.moveTo(left, y);
          ctx.lineTo(left + width, y);
          ctx.stroke();
          ctx.fillText(t.label, left + width - 4 * devicePixelRatio, y - 4 * devicePixelRatio);
        }
        ctx.restore();
      },
    },
  };
}

function dataTable(ts: number[], spec: ChartSpec): HTMLElement {
  const details = el("details");
  details.appendChild(el("summary", undefined, "Data table"));
  details.addEventListener(
    "toggle",
    () => {
      if (!details.open || details.querySelector("table")) return;
      const wrap = el("div", "table-wrap");
      const table = el("table");
      const head = el("tr");
      head.appendChild(el("th", undefined, "Time"));
      for (const s of spec.series) head.appendChild(el("th", undefined, s.label));
      table.appendChild(el("thead")).appendChild(head);
      const body = table.appendChild(el("tbody"));
      for (let i = ts.length - 1; i >= 0; i--) {
        if (spec.series.every((s) => s.values[i] == null)) continue;
        const tr = el("tr");
        tr.appendChild(el("td", undefined, timeFmt.format(new Date(ts[i] * 1000))));
        for (const s of spec.series) {
          const v = s.values[i];
          tr.appendChild(el("td", undefined, v == null ? "–" : spec.fmt(v)));
        }
        body.appendChild(tr);
      }
      wrap.appendChild(table);
      details.appendChild(wrap);
    },
    { once: false },
  );
  return details;
}

export interface Rendered {
  destroy(): void;
}

export function renderChart(host: HTMLElement, tsAll: number[], specIn: ChartSpec): Rendered {
  host.replaceChildren();
  const card = el("article", "card");
  card.append(el("h3", undefined, specIn.title), el("p", "desc", specIn.desc));
  if (specIn.note) card.appendChild(el("p", "desc", specIn.note));
  host.appendChild(card);

  const trimmed = specIn.series.length ? trim(tsAll, specIn.series) : null;
  if (!trimmed) {
    card.appendChild(el("div", "empty", specIn.emptyText ?? "No data in this range yet."));
    return { destroy() {} };
  }
  const spec = { ...specIn, series: trimmed.series };
  const ts = trimmed.ts;
  const labels = spec.series.map((s) => s.label);

  const plotEl = el("div", "plot");
  card.appendChild(plotEl);

  // Legend for 2+ series; line keys mirror the marks (solid/dashed).
  if (spec.series.length > 1) {
    const ul = el("ul", "legend");
    for (const s of spec.series) {
      const li = el("li");
      const key = el("span", s.dashed ? "key dashed" : "key");
      key.style.borderTopColor = css(`--series-${s.slot}`);
      li.append(key, document.createTextNode(s.label));
      ul.appendChild(li);
    }
    card.appendChild(ul);
  }
  card.appendChild(dataTable(ts, spec));

  const ink2 = css("--text-secondary");
  const grid = css("--grid");
  const axis = css("--axis");
  const surface = css("--surface-1");
  const tick = spec.axisFmt ?? spec.fmt;
  const axisFmt = (_u: uPlot, splits: number[]) => splits.map((v) => (v == null ? "" : tick(v)));

  const opts: uPlot.Options = {
    width: Math.max(280, plotEl.clientWidth || card.clientWidth - 32),
    height: 240,
    legend: { show: false },
    cursor: { drag: { x: false, y: false }, points: { size: 8, width: 2, fill: surface } },
    scales: {
      x: { time: true },
      y: {
        range: (_u, min, max) => {
          const lo = spec.yMin ?? Math.min(0, min);
          let hi = spec.yMax ?? (max > lo ? max + (max - lo) * 0.12 : lo + 1);
          for (const t of spec.thresholds ?? []) if (t.value * 1.15 > hi && t.value < max * 3) hi = t.value * 1.15;
          return [lo, hi];
        },
      },
    },
    axes: [
      { stroke: ink2, grid: { stroke: grid, width: 1 }, ticks: { stroke: axis, width: 1, size: 4 }, font: "12px system-ui" },
      {
        stroke: ink2,
        grid: { stroke: grid, width: 1 },
        ticks: { show: false },
        values: axisFmt,
        size: 52,
        font: "12px system-ui",
      },
    ],
    series: [
      {},
      ...spec.series.map((s) => ({
        label: s.label,
        stroke: css(`--series-${s.slot}`),
        width: 2,
        dash: s.dashed ? [6, 4] : undefined,
        points: { size: 6, width: 2, fill: surface },
        spanGaps: false,
      })),
    ],
    plugins: [tooltipPlugin(spec, labels), thresholdPlugin(spec)],
  };
  const data: uPlot.AlignedData = [ts, ...spec.series.map((s) => s.values as (number | null | undefined)[])];
  const u = new uPlot(opts, data, plotEl);
  const ro = new ResizeObserver(() => {
    const w = plotEl.clientWidth;
    if (w > 0 && Math.abs(w - u.width) > 1) u.setSize({ width: w, height: 240 });
  });
  ro.observe(plotEl);
  return {
    destroy() {
      ro.disconnect();
      u.destroy();
    },
  };
}
