#!/usr/bin/env python3
"""Generate grafana/baymesh-derived-health.json (stdlib only).

    python3 grafana/build_dashboard.py          # rewrite the JSON
    python3 grafana/build_dashboard.py --check  # exit 1 if the JSON is stale

Only derived metrics: nothing here re-charts what Meshview's /stats page
already shows (raw volume, node counts, role/hardware breakdowns).

Every query wraps raw series in last_over_time(): the poller writes every
15 min (fast) or hourly, and PromQL's 5-min lookback would otherwise
render them as isolated dots.
"""
import json
import os
import sys

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "baymesh-derived-health.json")
# Grafana's Amazon Managed Service for Prometheus plugin (SigV4). Core
# Prometheus SigV4 is deprecated in Grafana 12+, and Managed Grafana uses this
# plugin too.
DS_TYPE = "grafana-amazonprometheus-datasource"
DS = {"type": DS_TYPE, "uid": "${datasource}"}
J = 'job="baymesh-poller"'
FAST = "20m"    # lookback for fast-tier (15 min) series
SLOW = "75m"    # lookback for hourly-tier series
AGE = f"(time() - last_over_time(baymesh_gateway_last_seen_timestamp_seconds{{{J}}}[45m]))"  # matches alert rule

_panels = []
_y = 0


def _next_id():
    return len(_panels) + 1


def row(title, collapsed=False):
    global _y
    _panels.append({"type": "row", "id": _next_id(), "title": title, "collapsed": collapsed,
                    "gridPos": {"x": 0, "y": _y, "w": 24, "h": 1}, "panels": []})
    _y += 1


def panel(kind, title, targets, x, w, h, description="", unit=None, overrides=None,
          options=None, custom=None, thresholds=None, links=None, transformations=None):
    defaults = {"custom": custom or {}}
    if unit:
        defaults["unit"] = unit
    if thresholds:
        defaults["thresholds"] = {"mode": "absolute", "steps": thresholds}
    if links:
        defaults["links"] = links
    p = {
        "type": kind, "id": _next_id(), "title": title, "description": description,
        "datasource": DS, "gridPos": {"x": x, "y": _y, "w": w, "h": h},
        "targets": [{"datasource": DS, "refId": chr(65 + i), **t} for i, t in enumerate(targets)],
        "fieldConfig": {"defaults": defaults, "overrides": overrides or []},
        "options": options or {},
    }
    if transformations:
        p["transformations"] = transformations
    _panels.append(p)
    return p


def end_row(h):
    global _y
    _y += h


def ts(expr, legend, **kw):
    return {"expr": expr, "legendFormat": legend, "range": True, "instant": False, **kw}


def inst(expr, legend="", **kw):
    return {"expr": expr, "legendFormat": legend, "range": False, "instant": True, **kw}


LINE = {"drawStyle": "line", "lineWidth": 2, "fillOpacity": 0, "spanNulls": 3600000,
        "showPoints": "never"}
STACK_PCT = {**LINE, "fillOpacity": 60, "lineWidth": 1, "stacking": {"mode": "percent", "group": "A"}}
LEGEND = {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
          "tooltip": {"mode": "multi", "sort": "desc"}}


def build():
    _panels.clear()
    global _y
    _y = 0

    # ---------------------------------------------------------------- status
    row("Alert status")
    panel("stat", "Gateways silent 48h–7d",
          [inst(f"count(({AGE} > 172800) < 604800) or vector(0)")], 0, 6, 4,
          "MQTT gateways Meshview hasn't seen for 48h–7d. Same window as the "
          "BaymeshGatewaySilent alert (which also requires the gateway to have been seen "
          "healthy since monitoring began).",
          thresholds=[{"color": "green", "value": None}, {"color": "orange", "value": 1},
                      {"color": "red", "value": 10}])
    panel("stat", "Packet volume vs 7-day median",
          [inst("baymesh:packets_last_hour:ratio_to_median_7d")], 6, 6, 4,
          "Trailing-hour packets / 7-day median (recording rule). Alerts below 40% or above 300%.",
          unit="percentunit",
          thresholds=[{"color": "red", "value": None}, {"color": "green", "value": 0.4},
                      {"color": "red", "value": 3}])
    panel("stat", "Gateways tracked (8d roster)",
          [inst(f"last_over_time(baymesh_gateways_tracked{{{J}}}[{FAST}])")], 12, 6, 4,
          "MQTT gateways Meshview saw in the last 8 days. Per-gateway series are capped at 250.")
    panel("stat", "Poller endpoints OK",
          [inst(f"sum(last_over_time(baymesh_poller_up{{{J}}}[{SLOW}])) / "
                f"count(last_over_time(baymesh_poller_up{{{J}}}[{SLOW}]))")], 18, 6, 4,
          "Share of Meshview endpoints whose latest fetch succeeded.", unit="percentunit",
          thresholds=[{"color": "red", "value": None}, {"color": "orange", "value": 0.5},
                      {"color": "green", "value": 1}])
    end_row(4)

    # ---------------------------------------------------------------- efficiency
    row("Network efficiency")
    panel("timeseries", "Average gateways per packet",
          [ts(f'last_over_time(baymesh_avg_gateways_per_packet{{{J},window="1h"}}[{FAST}])', "trailing 1h"),
           ts(f'last_over_time(baymesh_avg_gateways_per_packet{{{J},window="1d"}}[{SLOW}])', "trailing 1d")],
          0, 12, 8,
          "Observation rows / packets across the whole mesh: how many MQTT gateways hear "
          "a typical packet. Falling = less redundant uplink coverage. Meshview's total_seen "
          "counts observation rows, so a gateway reporting a packet twice counts twice: "
          "read it as a trend, not an exact gateway count.",
          custom=LINE, options=LEGEND)
    panel("timeseries", "Packet volume anomaly (ratio to 7-day median)",
          [ts("baymesh:packets_last_hour:ratio_to_median_7d", "volume / 7d median")],
          12, 12, 8,
          "Raw hourly volume is already charted by Meshview; this shows only the anomaly "
          "signal the alerts use. Dashed lines = alert thresholds.",
          unit="percentunit",
          custom={**LINE, "thresholdsStyle": {"mode": "dashed"}},
          thresholds=[{"color": "red", "value": None}, {"color": "transparent", "value": 0.4},
                      {"color": "red", "value": 3}],
          options=LEGEND)
    end_row(8)

    # ---------------------------------------------------------------- topology
    row("Topology (Meshview 12h edge graph, hourly)")
    panel("timeseries", "Node degree percentiles — $edge_type",
          [ts(f'last_over_time(baymesh_node_degree{{{J},type="$edge_type"}}[{SLOW}])', "{{quantile}}")],
          0, 12, 8,
          "Distinct neighbours per node in the last-12h edge graph (A→B and B→A counted "
          "once). neighbor = NeighborInfo reports; traceroute = hops seen in completed "
          "traceroutes (closest proxy for the routed backbone); all = union.",
          custom=LINE, options=LEGEND)
    panel("timeseries", "Graph size — $edge_type",
          [ts(f'last_over_time(baymesh_edge_nodes{{{J},type="$edge_type"}}[{SLOW}])', "nodes with ≥1 edge"),
           ts(f'last_over_time(baymesh_edges{{{J},type="$edge_type"}}[{SLOW}])', "distinct node pairs")],
          12, 12, 8, "Context for the degree percentiles.", custom=LINE, options=LEGEND)
    end_row(8)

    # ---------------------------------------------------------------- firmware
    row("Gateway firmware adoption")
    panel("timeseries", "Gateway firmware mix — major.minor",
          [ts(f'last_over_time(baymesh_gateway_firmware_minor_nodes{{{J},minor!="unknown"}}[{SLOW}])',
              "{{minor}}")],
          0, 9, 8,
          "Share of MQTT gateways (active 7d) on each firmware line, among gateways that "
          "report a version. Meshview has a version for only ~1/3 of gateways and almost no "
          "non-gateway nodes, so this is gateway firmware, not whole-mesh.",
          custom=STACK_PCT, options=LEGEND)
    panel("timeseries", "Gateway firmware mix — release",
          [ts(f'last_over_time(baymesh_gateway_firmware_nodes{{{J},version!="unknown"}}[{SLOW}])',
              "{{version}}")],
          9, 9, 8,
          "Top 8 patch releases (build hash stripped); the rest fold into 'other'.",
          custom=STACK_PCT, options=LEGEND)
    panel("timeseries", "Gateways reporting a version",
          [ts(f'sum(last_over_time(baymesh_gateway_firmware_minor_nodes{{{J},minor!="unknown"}}[{SLOW}])) / '
              f'sum(last_over_time(baymesh_gateway_firmware_minor_nodes{{{J}}}[{SLOW}]))', "known / all")],
          18, 6, 8, "Coverage of the firmware panels: if this drops, the mix is less representative.",
          unit="percentunit", custom=LINE, options=LEGEND)
    end_row(8)

    # ---------------------------------------------------------------- talkers
    row("Talker concentration (trailing day, hourly)")
    panel("timeseries", "Share of traffic from top senders",
          [ts(f'last_over_time(baymesh_talker_share{{{J},basis="observations"}}[{SLOW}])',
              "{{rank}} · observations"),
           ts(f'last_over_time(baymesh_talker_share{{{J},basis="packets"}}[{SLOW}])',
              "{{rank}} · packets (lower bound)")],
          0, 24, 8,
          "Top-N senders' share of the day's traffic. observations: exact (Meshview ranks "
          "senders by observations). packets: top-N by packets sent among the top 100 by "
          "observations, so a lower bound. Rising = a few nodes dominate airtime. No node "
          "IDs are stored: see Meshview /top for who.",
          unit="percentunit",
          custom=LINE,
          overrides=[{"matcher": {"id": "byRegexp", "options": ".*packets.*"},
                      "properties": [{"id": "custom.lineStyle",
                                      "value": {"fill": "dash", "dash": [10, 10]}}]}],
          options=LEGEND)
    end_row(8)

    # ---------------------------------------------------------------- gateways
    row("MQTT gateway liveness")
    panel("table", "Gateways silent 48h–7d (now)",
          [inst(f"sort_desc(({AGE} > 172800) < 604800)", format="table")],
          0, 12, 9,
          "Gateways currently in the alert window. Click a row to open it on Meshview.",
          unit="s",
          links=[{"title": "Open on Meshview", "targetBlank": True,
                  "url": "https://meshview.bayme.sh/node/${__data.fields.node_id}"}],
          transformations=[{"id": "organize", "options": {
              "excludeByName": {"Time": True, "job": True},
              "renameByName": {"Value": "silent for", "gateway": "gateway", "node_id": "node_id"}}}],
          options={"showHeader": True, "sortBy": [{"displayName": "silent for", "desc": True}]})
    panel("timeseries", "Gateways silent >48h over time",
          [ts(f"count({AGE} > 172800) or vector(0)", "silent >48h (within 8d roster)"),
           ts(f"count(({AGE} > 172800) < 604800) or vector(0)", "silent 48h–7d (alert window)")],
          12, 12, 9, "Gateways drop out of the roster after 8 days of silence.",
          custom=LINE, options=LEGEND)
    end_row(9)

    # ---------------------------------------------------------------- poller
    row("Poller health")
    panel("timeseries", "Endpoint fetch OK",
          [ts(f"last_over_time(baymesh_poller_up{{{J}}}[{SLOW}])", "{{endpoint}}")],
          0, 12, 7, "1 = last fetch of this Meshview endpoint succeeded.",
          custom={**LINE, "drawStyle": "line", "lineInterpolation": "stepAfter"},
          options=LEGEND)
    panel("timeseries", "Endpoint fetch time",
          [ts(f"last_over_time(baymesh_poller_fetch_seconds{{{J}}}[{SLOW}])", "{{endpoint}}")],
          12, 12, 7, "Seconds per Meshview request (incl. retries). /api/stats/top is ~17 s.",
          unit="s", custom=LINE, options=LEGEND)
    end_row(7)

    return {
        "title": "BayMesh — derived mesh health",
        "uid": "baymesh-derived-health",
        "description": "Long-term derived health trends for the Bay Area Meshtastic mesh "
                       "(source: meshview.bayme.sh API). Complements, does not duplicate, "
                       "Meshview's /stats page.",
        "tags": ["baymesh", "meshtastic"],
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "editable": True,
        "graphTooltip": 1,
        "refresh": "15m",
        "time": {"from": "now-30d", "to": "now"},
        "links": [{"title": "Meshview stats", "type": "link", "url": "https://meshview.bayme.sh/stats",
                   "targetBlank": True}],
        "templating": {"list": [
            {"name": "datasource", "label": "AMP data source", "type": "datasource",
             "query": DS_TYPE, "current": {}, "hide": 0, "refresh": 1},
            {"name": "edge_type", "label": "Edge type", "type": "custom",
             "query": "all,neighbor,traceroute",
             "current": {"text": "all", "value": "all"},
             "options": [{"text": t, "value": t, "selected": t == "all"}
                         for t in ("all", "neighbor", "traceroute")],
             "hide": 0},
        ]},
        "annotations": {"list": []},
        "panels": list(_panels),
    }


def render():
    return json.dumps(build(), indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    text = render()
    if "--check" in sys.argv:
        current = open(OUT, encoding="utf-8").read() if os.path.exists(OUT) else ""
        if current != text:
            print(f"{OUT} is stale; run python3 grafana/build_dashboard.py", file=sys.stderr)
            sys.exit(1)
        print("dashboard JSON up to date")
        sys.exit(0)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"wrote {OUT} ({len(build()['panels'])} panels)")
