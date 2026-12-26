#!/usr/bin/env python3
"""BayMesh mesh-health poller: Meshview API -> derived health metrics ->
Prometheus remote-write -> Amazon Managed Service for Prometheus (AMP).

Only *derived* series that Meshview does not already chart are emitted
(see README.md "Plan"). Raw counts Meshview already publishes (active
nodes, per-channel volume, role/hardware breakdowns, daily snapshots) are
deliberately not duplicated. No location data is fetched or emitted.

Standard library only, so it runs unchanged locally and in Lambda.

CLI:
    python3 poller.py --dry-run [--tier fast|hourly|all]   # live fetch, build+sign, send nothing
    python3 poller.py --synthetic                          # no fetch; one synthetic series
    python3 poller.py --send --tier fast                   # real write; needs AMP_WORKSPACE_ID,
                                                           # AWS_REGION and AWS credentials in env
    python3 poller.py --budget                             # print worst-case samples/month
    python3 poller.py --query 'count({job="baymesh-poller"})'  # verify data landed (aps:QueryMetrics)

Lambda: handler is lambda_handler; EventBridge passes {"tier": "fast"} or
{"tier": "hourly"}. Set AMP_WORKSPACE_ID (region + credentials come from
the runtime / execution role).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

import prompb
import sigv4
import snappy_min

API_BASE = os.environ.get("MESHVIEW_BASE", "https://meshview.bayme.sh")
# Optional operator contact appended to the User-Agent (e.g. a URL or handle);
# set it in the Lambda env so Meshview's operators can reach whoever runs this.
CONTACT = os.environ.get("POLLER_CONTACT", "")
USER_AGENT = ("baymesh-health-poller/0.2 (+https://meshview.bayme.sh/api.html; "
              "derived-metrics poll, 2 req/15min + 4 req/h"
              + (f"; contact: {CONTACT}" if CONTACT else "") + ")")
JOB = "baymesh-poller"      # constant label on every series; AMP label-set limit keys on it

# --- politeness -----------------------------------------------------------
FETCH_TIMEOUT_S = 30        # /api/stats/top takes ~17 s (probed 2026-12-26)
MAX_RETRIES = 2             # only for 5xx / 429 / connection reset; never for timeouts or 4xx
BACKOFF_BASE_S = 2.0        # 2 s, 4 s (+ jitter); Retry-After honoured, capped
RETRY_AFTER_CAP_S = 30.0
INTER_REQUEST_PAUSE_S = 0.5  # sequential requests, small gap between them

# --- cardinality caps -----------------------------------------------------
GATEWAY_ROSTER_DAYS = 8     # alert window is 48h..7d; 8d roster covers it with margin
GATEWAY_MAX_SERIES = 250    # ~156 today; overflow drops the longest-silent, counted
FIRMWARE_VERSION_CAP = 8    # patch versions (build hash stripped); tail -> "other"
FIRMWARE_MINOR_CAP = 4      # major.minor; tail -> "other"
TALKER_RANKS = (1, 5, 10)
DEGREE_QUANTILES = ((0.5, "p50"), (0.9, "p90"), (0.99, "p99"), (1.0, "max"))
EDGE_TYPES = ("neighbor", "traceroute")

# --- cadence --------------------------------------------------------------
TIER_RUNS_PER_MONTH = {"fast": 30 * 24 * 4, "hourly": 30 * 24}   # every 15 min / every hour
AMP_FREE_SAMPLES_PER_MONTH = 40_000_000
SAMPLE_BUDGET_PER_MONTH = 2_400_000   # self-imposed ceiling, well inside the free tier

# Endpoint name -> (tier, path). Every /api/nodes call uses fields= so
# names and positions are never downloaded. /api/stats?node= is NOT used:
# it always returns zeros (documented Meshview limitation).
# The gateway roster is fetched without days_active (the 8-day window is
# applied here): it was the fastest variant in repeated probes (0.8-1.7 s vs
# up to 30 s+ when Meshview is busy), and it's the alert-critical call, so it
# goes first.
ENDPOINTS = {
    "gateways": ("fast", "/api/nodes?is_mqtt_gateway=true&fields=last_seen_us"),
    "stats_count_1h": ("fast", "/api/stats/count?period_type=hour&length=1"),
    "gateway_facets_7d": ("hourly", "/api/nodes/facets?is_mqtt_gateway=true&days_active=7"),
    "edges": ("hourly", "/api/edges"),
    "stats_count_1d": ("hourly", "/api/stats/count?period_type=day&length=1"),
    "stats_top_1d": ("hourly", "/api/stats/top?period_type=day&length=1&limit=100&active=true"),
}

# Metric registry: name -> (tier, worst-case series count, help).
# The dashboard, alert rules and the budget test are checked against it.
_N_EP = {t: sum(1 for tt, _ in ENDPOINTS.values() if tt == t) for t in TIER_RUNS_PER_MONTH}
METRICS = {
    "baymesh_packets_last_hour": ("fast", 1,
        "Packets imported in the trailing hour (input to the volume-anomaly alert only)"),
    "baymesh_avg_gateways_per_packet": ("both", 2,
        "Observation rows / packets, window=1h (fast) and window=1d (hourly)"),
    "baymesh_gateway_last_seen_timestamp_seconds": ("fast", GATEWAY_MAX_SERIES,
        "Unix time Meshview last saw each MQTT gateway node (labels: gateway, node_id)"),
    "baymesh_gateways_tracked": ("fast", 1,
        f"MQTT gateways active in the last {GATEWAY_ROSTER_DAYS}d returned by Meshview"),
    "baymesh_gateway_series_dropped": ("fast", 1,
        "Gateways not emitted because GATEWAY_MAX_SERIES was exceeded"),
    "baymesh_gateway_firmware_nodes": ("hourly", FIRMWARE_VERSION_CAP + 2,
        "Gateways active 7d by firmware patch version (+other, unknown)"),
    "baymesh_gateway_firmware_minor_nodes": ("hourly", FIRMWARE_MINOR_CAP + 2,
        "Gateways active 7d by firmware major.minor (+other, unknown)"),
    "baymesh_edges": ("hourly", len(EDGE_TYPES) + 1,
        "Distinct undirected node pairs in Meshview's 12h edge graph, by type (+all)"),
    "baymesh_edge_nodes": ("hourly", len(EDGE_TYPES) + 1,
        "Nodes with at least one edge, by type (+all)"),
    "baymesh_node_degree": ("hourly", (len(EDGE_TYPES) + 1) * len(DEGREE_QUANTILES),
        "Distinct-neighbour degree percentiles, by edge type and quantile"),
    "baymesh_talker_share": ("hourly", 2 * len(TALKER_RANKS),
        "Share of the day's traffic from the top-N senders; basis=observations (exact) "
        "or packets (lower bound)"),
    "baymesh_poller_up": ("both", len(ENDPOINTS),
        "1 if the endpoint fetch succeeded this run, else 0"),
    "baymesh_poller_fetch_seconds": ("both", len(ENDPOINTS),
        "Wall-clock seconds for the endpoint fetch (incl. retries)"),
}


# ---------------------------------------------------------------- fetch ---

class MeshviewUnavailable(Exception):
    """Meshview answered 5xx/429 after retries: skip the rest of this run."""


def _retry_after_seconds(err: urllib.error.HTTPError):
    value = err.headers.get("Retry-After") if err.headers else None
    try:
        return min(RETRY_AFTER_CAP_S, max(0.0, float(value)))
    except (TypeError, ValueError):
        return None


def fetch_json(path: str, *, timeout: float = FETCH_TIMEOUT_S, retries: int = MAX_RETRIES,
               deadline: float | None = None, opener=urllib.request.urlopen,
               sleep=time.sleep, clock=time.monotonic):
    """GET one Meshview endpoint politely. Returns (parsed_json, elapsed_seconds).

    Retries only on 5xx, 429 and connection resets, with exponential backoff
    (Retry-After honoured). A timeout is *not* retried: a slow server is
    already struggling. Gives up early rather than overrun `deadline`
    (a clock() value). Raises MeshviewUnavailable if the server keeps
    returning 5xx/429, so the caller can stop polling for this run.
    """
    req = urllib.request.Request(API_BASE + path, headers={
        "User-Agent": USER_AGENT, "Accept": "application/json"})
    start = clock()
    attempt = 0
    while True:
        try:
            with opener(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode()), clock() - start
        except urllib.error.HTTPError as err:
            if err.code != 429 and err.code < 500:
                raise                                   # 4xx: our bug, don't retry
            delay = _retry_after_seconds(err)
            final = MeshviewUnavailable(f"HTTP {err.code} for {path}")
        except (ConnectionResetError, ConnectionRefusedError) as err:
            delay, final = None, MeshviewUnavailable(f"{type(err).__name__} for {path}")
        except urllib.error.URLError as err:
            if isinstance(err.reason, (ConnectionResetError, ConnectionRefusedError)):
                delay, final = None, MeshviewUnavailable(f"{err.reason!r} for {path}")
            else:
                raise                                   # DNS, TLS, timeout: no retry
        except (socket.timeout, TimeoutError):
            raise
        if attempt >= retries:
            raise final
        if delay is None:
            delay = BACKOFF_BASE_S * (2 ** attempt) + random.uniform(0, 1)
        if deadline is not None and clock() + delay + timeout > deadline:
            raise final                                 # no time left for another try
        attempt += 1
        sleep(delay)


# -------------------------------------------------------------- metrics ---

def _percentile(sorted_vals, q):
    """Nearest-rank percentile on a sorted list (q=1.0 -> max)."""
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(q * len(sorted_vals)))
    return float(sorted_vals[idx])


_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def _firmware_buckets(facet_values):
    """Gateway firmware facet -> ({patch: n}, {minor: n}), each capped with
    "other" for the tail and "unknown" for null. Build hashes are stripped so
    "2.7.15.567b8ea" and "2.7.15" count together."""
    patch, minor = Counter(), Counter()
    unknown = other_fmt = 0
    for fv in facet_values:
        value, count = fv.get("value"), int(fv.get("count") or 0)
        if value is None or str(value).strip() == "":
            unknown += count
            continue
        m = _VERSION_RE.match(str(value).strip())
        if not m:
            other_fmt += count
            continue
        patch[".".join(m.groups())] += count
        minor[".".join(m.groups()[:2])] += count

    def cap(counter, n):
        def vkey(v):
            return tuple(int(x) for x in v.split("."))
        ranked = sorted(counter.items(), key=lambda kv: (-kv[1], tuple(-x for x in vkey(kv[0]))))
        head, tail = ranked[:n], ranked[n:]
        out = dict(head)
        rest = sum(c for _, c in tail) + other_fmt
        if rest:
            out["other"] = rest
        if unknown:
            out["unknown"] = unknown
        return out

    return cap(patch, FIRMWARE_VERSION_CAP), cap(minor, FIRMWARE_MINOR_CAP)


def _degree_stats(edges):
    """Undirected, de-duplicated adjacency per edge type (+ "all").
    Returns {type: (distinct_pairs, sorted_degrees)}."""
    adj = {t: defaultdict(set) for t in (*EDGE_TYPES, "all")}
    for e in edges:
        a, b, t = e.get("from"), e.get("to"), e.get("type")
        if a is None or b is None or a == b:
            continue
        for key in ((t, "all") if t in EDGE_TYPES else ("all",)):
            adj[key][a].add(b)
            adj[key][b].add(a)
    out = {}
    for t, nbrs in adj.items():
        degrees = sorted(len(s) for s in nbrs.values())
        out[t] = (sum(degrees) // 2, degrees)
    return out


def build_metrics(now_ms: int, tier: str = "all", fetcher=None, deadline: float | None = None,
                  pause=time.sleep):
    """Fetch the endpoints for `tier` and build derived series.

    Returns (series, report): series is [(labels, value, ts_ms), ...];
    report holds headline values for logs/CLI. A failed endpoint degrades
    to missing series + baymesh_poller_up{endpoint}=0. If Meshview answers
    5xx/429 after retries, remaining fetches in this run are skipped.
    """
    if tier not in ("fast", "hourly", "all"):
        raise ValueError(f"unknown tier {tier!r}")
    if fetcher is None:
        def fetcher(path):
            return fetch_json(path, deadline=deadline)
    wanted = {"fast", "hourly"} if tier == "all" else {tier}
    series, report = [], {"tier": tier}
    meshview_down = False
    first_fetch = True

    def add(name, value, **labels):
        assert name in METRICS, f"unregistered metric {name}"
        series.append(({**labels, "job": JOB, "__name__": name}, float(value), now_ms))

    def fetch(name):
        nonlocal meshview_down, first_fetch
        ep_tier, path = ENDPOINTS[name]
        if ep_tier not in wanted:
            return None
        if meshview_down:
            print(f"WARN skip {name}: Meshview unavailable earlier this run", file=sys.stderr)
            add("baymesh_poller_up", 0, endpoint=name)
            return None
        if not first_fetch:
            pause(INTER_REQUEST_PAUSE_S)
        first_fetch = False
        try:
            data, elapsed = fetcher(path)
        except MeshviewUnavailable as exc:
            meshview_down = True
            print(f"WARN fetch {name} failed, backing off for this run: {exc}", file=sys.stderr)
            add("baymesh_poller_up", 0, endpoint=name)
            return None
        except Exception as exc:  # noqa: BLE001 - degrade, don't die
            print(f"WARN fetch {name} ({path}) failed: {exc!r}", file=sys.stderr)
            add("baymesh_poller_up", 0, endpoint=name)
            return None
        add("baymesh_poller_up", 1, endpoint=name)
        add("baymesh_poller_fetch_seconds", elapsed, endpoint=name)
        return data

    # ------------------------------------------------ fast tier (15 min)
    gateways = fetch("gateways")
    if gateways is not None:
        cutoff_us = (now_ms / 1000 - GATEWAY_ROSTER_DAYS * 86400) * 1e6
        roster = [(n["node_id"], n["last_seen_us"]) for n in gateways.get("nodes", [])
                  if n.get("node_id") is not None and n.get("last_seen_us")
                  and n["last_seen_us"] >= cutoff_us]
        roster.sort(key=lambda r: -r[1])                  # most recently seen first
        kept, dropped = roster[:GATEWAY_MAX_SERIES], roster[GATEWAY_MAX_SERIES:]
        for node_id, last_seen_us in kept:
            add("baymesh_gateway_last_seen_timestamp_seconds", last_seen_us / 1e6,
                gateway=f"!{int(node_id) & 0xFFFFFFFF:08x}", node_id=str(int(node_id)))
        add("baymesh_gateways_tracked", len(roster))
        add("baymesh_gateway_series_dropped", len(dropped))
        now_s = now_ms / 1000
        report["gateways_tracked"] = len(roster)
        report["gateways_silent_48h_7d"] = sum(
            1 for _, ls in roster if 48 * 3600 < now_s - ls / 1e6 < 7 * 86400)

    count_1h = fetch("stats_count_1h")
    if count_1h is not None:
        packets, seen = count_1h.get("total_packets", 0), count_1h.get("total_seen", 0)
        add("baymesh_packets_last_hour", packets)
        report["packets_last_hour"] = packets
        if packets:
            add("baymesh_avg_gateways_per_packet", seen / packets, window="1h")
            report["avg_gateways_per_packet_1h"] = round(seen / packets, 2)

    # ------------------------------------------------ hourly tier
    facets = fetch("gateway_facets_7d")
    if facets is not None:
        fw = facets.get("facets", {}).get("firmware", [])
        by_patch, by_minor = _firmware_buckets(fw)
        for version, n in by_patch.items():
            add("baymesh_gateway_firmware_nodes", n, version=version)
        for minor, n in by_minor.items():
            add("baymesh_gateway_firmware_minor_nodes", n, minor=minor)
        known = sum(n for k, n in by_minor.items() if k != "unknown")
        report["gateway_firmware_known"] = f"{known}/{facets.get('total', '?')}"
        report["gateway_firmware_minor"] = by_minor

    edges = fetch("edges")
    if edges is not None and "edges" in edges:
        stats = _degree_stats(edges["edges"])
        for etype, (pairs, degrees) in stats.items():
            add("baymesh_edges", pairs, type=etype)
            add("baymesh_edge_nodes", len(degrees), type=etype)
            for q, label in DEGREE_QUANTILES:
                add("baymesh_node_degree", _percentile(degrees, q), type=etype, quantile=label)
        report["edges_distinct_pairs"] = {t: s[0] for t, s in stats.items()}
        report["degree_all_p50_p90_max"] = [_percentile(stats["all"][1], q) for q in (0.5, 0.9, 1.0)]

    count_1d = fetch("stats_count_1d")
    if count_1d is not None and count_1d.get("total_packets"):
        add("baymesh_avg_gateways_per_packet",
            count_1d["total_seen"] / count_1d["total_packets"], window="1d")
        report["avg_gateways_per_packet_1d"] = round(
            count_1d["total_seen"] / count_1d["total_packets"], 2)

    # Skip the slowest call (~17 s) if its denominator is unavailable.
    top = None
    if ENDPOINTS["stats_top_1d"][0] in wanted:
        if meshview_down or (count_1d and count_1d.get("total_packets")):
            top = fetch("stats_top_1d")   # when meshview_down this just records up=0
        else:
            print("WARN skip stats_top_1d: no day packet total to divide by", file=sys.stderr)
            add("baymesh_poller_up", 0, endpoint="stats_top_1d")
    if top and top.get("nodes") and count_1d:
        nodes = top["nodes"]
        # /api/stats/top is sorted by `seen` (desc): observation share is exact.
        seen_desc = sorted((int(n.get("seen") or 0) for n in nodes), reverse=True)
        # Packet share: top-N by `sent` among the top-100-by-seen -> a lower bound.
        sent_desc = sorted((int(n.get("sent") or 0) for n in nodes), reverse=True)
        total_seen, total_packets = count_1d.get("total_seen") or 0, count_1d["total_packets"]
        for k in TALKER_RANKS:
            if total_seen:
                add("baymesh_talker_share", min(1.0, sum(seen_desc[:k]) / total_seen),
                    basis="observations", rank=f"top{k}")
            add("baymesh_talker_share", min(1.0, sum(sent_desc[:k]) / total_packets),
                basis="packets", rank=f"top{k}")
        report["top10_share_observations"] = round(sum(seen_desc[:10]) / total_seen, 4) if total_seen else None
        report["top10_share_packets_lower_bound"] = round(sum(sent_desc[:10]) / total_packets, 4)

    return series, report


def monthly_sample_budget():
    """Worst-case samples/month at the configured caps and cadences."""
    total = 0
    detail = {}
    for name, (tier, n_series, _help) in METRICS.items():
        if tier == "both":
            if name in ("baymesh_poller_up", "baymesh_poller_fetch_seconds"):
                runs = sum(_N_EP[t] * TIER_RUNS_PER_MONTH[t] for t in _N_EP)
                samples = runs
            else:  # one series per tier
                samples = sum(TIER_RUNS_PER_MONTH.values())
        else:
            samples = n_series * TIER_RUNS_PER_MONTH[tier]
        detail[name] = samples
        total += samples
    return total, detail


def synthetic_series(now_ms: int):
    return [({"__name__": "baymesh_spike_test", "source": "synthetic", "job": JOB}, 1.0, now_ms)]


# ---------------------------------------------------------- remote-write ---

def amp_url(workspace_id: str, region: str) -> str:
    return (f"https://aps-workspaces.{region}.amazonaws.com"
            f"/workspaces/{workspace_id}/api/v1/remote_write")


def build_signed_request(series, workspace_id, region,
                         access_key, secret_key, session_token=""):
    """Encode + compress + SigV4-sign. Returns (url, headers, body, stats)."""
    protobuf = prompb.encode_write_request(series)
    body = snappy_min.compress(protobuf)
    url = amp_url(workspace_id, region)
    headers = sigv4.sign_request(
        "POST", url, body,
        access_key=access_key, secret_key=secret_key,
        session_token=session_token, region=region, service="aps",
        extra_headers={
            "Content-Type": "application/x-protobuf",
            "Content-Encoding": "snappy",
            "X-Prometheus-Remote-Write-Version": "0.1.0",
            "User-Agent": USER_AGENT,
        })
    stats = {"series": len(series), "samples": len(series),
             "protobuf_bytes": len(protobuf), "snappy_bytes": len(body)}
    return url, headers, body, stats


def round_trip_check(series, body: bytes) -> None:
    """Decode snappy+protobuf back and assert it matches what was built."""
    decoded = prompb.decode_write_request(snappy_min.decompress(body))
    expected = sorted((tuple(sorted(l.items())), v, ts) for l, v, ts in series)
    got = sorted((tuple(sorted(l.items())), v, ts) for l, v, ts in decoded)
    assert got == expected, "round-trip mismatch between built and decoded series"


def send(url, headers, body, timeout=30):
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def query_amp(expr: str, workspace_id: str, region: str, access_key: str, secret_key: str,
              session_token: str = "", timeout: float = 30):
    """Instant PromQL query against AMP (SigV4 GET). Needs aps:QueryMetrics.
    For verifying the first live write without extra tooling."""
    qs = "query=" + urllib.parse.quote(expr, safe="-_.~")   # AWS canonical encoding
    url = (f"https://aps-workspaces.{region}.amazonaws.com/workspaces/{workspace_id}"
           f"/api/v1/query?{qs}")
    headers = sigv4.sign_request("GET", url, b"", access_key=access_key, secret_key=secret_key,
                                 session_token=session_token, region=region, service="aps",
                                 extra_headers={"User-Agent": USER_AGENT})
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def _redact(headers: dict) -> dict:
    out = dict(headers)
    if "Authorization" in out:
        out["Authorization"] = re.sub(r"Signature=[0-9a-f]+",
                                      "Signature=<redacted>", out["Authorization"])
    if "X-Amz-Security-Token" in out:
        out["X-Amz-Security-Token"] = "<redacted>"
    return out


# ----------------------------------------------------------------- main ---

def _env_target(flag: str):
    """(workspace, region, access, secret, token) from env, or None after printing what's missing."""
    workspace = os.environ.get("AMP_WORKSPACE_ID", "")
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION", "")
    access = os.environ.get("AWS_ACCESS_KEY_ID", "")
    secret = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
    token = os.environ.get("AWS_SESSION_TOKEN", "")
    missing = [n for n, v in [("AMP_WORKSPACE_ID", workspace), ("AWS_REGION", region),
                              ("AWS_ACCESS_KEY_ID", access),
                              ("AWS_SECRET_ACCESS_KEY", secret)] if not v]
    if missing:
        print(f"ERROR {flag} needs env vars: {', '.join(missing)}", file=sys.stderr)
        return None
    return workspace, region, access, secret, token


def run(send_for_real: bool, synthetic: bool, tier: str = "all",
        deadline: float | None = None, verbose: bool = False) -> int:
    if send_for_real:
        target = _env_target("--send")
        if target is None:
            return 2
        workspace, region, access, secret, token = target

    now_ms = int(time.time() * 1000)
    if synthetic:
        series, report = synthetic_series(now_ms), {"synthetic": True}
    else:
        series, report = build_metrics(now_ms, tier=tier, deadline=deadline)
    print("headline:", json.dumps(report, default=str))
    by_name = Counter(l["__name__"] for l, _, _ in series)
    print("series by metric:", json.dumps(dict(sorted(by_name.items()))))
    if verbose:
        for labels, value, _ts in sorted(series, key=lambda s: sorted(s[0].items())):
            lbl = ",".join(f'{k}="{v}"' for k, v in sorted(labels.items()) if k != "__name__")
            print(f"  {labels['__name__']}{{{lbl}}} {value:g}")

    if not send_for_real:
        # Placeholder workspace + obviously-fake test credentials (AWS docs example key).
        workspace, region = "ws-00000000-0000-0000-0000-000000000000", "us-west-2"
        access, secret, token = "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", ""

    if not series:
        print("ERROR no series built", file=sys.stderr)
        return 1
    url, headers, body, stats = build_signed_request(
        series, workspace, region, access, secret, token)
    round_trip_check(series, body)
    print(f"payload: {stats['series']} series/samples, "
          f"{stats['protobuf_bytes']} B protobuf -> {stats['snappy_bytes']} B snappy; "
          f"round-trip decode OK")
    print("POST", url)
    for k, v in _redact(headers).items():
        print(f"  {k}: {v}")

    if not send_for_real:
        print("DRY RUN: nothing sent.")
        return 0
    status, text = send(url, headers, body)
    print(f"AMP responded HTTP {status} {text[:500]}")
    return 0 if status in (200, 204) else 1


def lambda_handler(event, context):
    tier = (event or {}).get("tier", "fast")
    if tier not in ("fast", "hourly"):
        raise ValueError(f"unknown tier {tier!r}")
    deadline = None
    if context is not None and hasattr(context, "get_remaining_time_in_millis"):
        # leave 10 s for encode + remote-write
        deadline = time.monotonic() + context.get_remaining_time_in_millis() / 1000 - 10
    rc = run(send_for_real=True, synthetic=False, tier=tier, deadline=deadline)
    if rc != 0:
        raise RuntimeError(f"remote-write failed rc={rc}")
    return {"ok": True, "tier": tier}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="fetch live API, build+sign, print, send nothing (default)")
    mode.add_argument("--synthetic", action="store_true",
                      help="dry-run with one synthetic series, no API fetch")
    mode.add_argument("--send", action="store_true",
                      help="real remote-write using env credentials")
    mode.add_argument("--budget", action="store_true",
                      help="print worst-case samples/month and exit")
    mode.add_argument("--query", metavar="PROMQL",
                      help="instant PromQL query against AMP (needs aps:QueryMetrics), then exit")
    ap.add_argument("--tier", choices=("fast", "hourly", "all"), default="all",
                    help="which endpoint set to poll (Lambda uses fast / hourly)")
    ap.add_argument("-v", "--verbose", action="store_true", help="print every series")
    args = ap.parse_args()
    if args.query:
        target = _env_target("--query")
        if target is None:
            sys.exit(2)
        status, result = query_amp(args.query, *target)
        print(f"HTTP {status}")
        print(json.dumps(result, indent=1) if isinstance(result, dict) else result[:2000])
        sys.exit(0 if status == 200 else 1)
    if args.budget:
        total, detail = monthly_sample_budget()
        for name, n in sorted(detail.items(), key=lambda kv: -kv[1]):
            print(f"{n:>10,}  {name}")
        print(f"{total:>10,}  TOTAL worst case/month "
              f"({total / AMP_FREE_SAMPLES_PER_MONTH:.1%} of AMP 40M free; "
              f"ceiling {SAMPLE_BUDGET_PER_MONTH:,})")
        sys.exit(0)
    sys.exit(run(send_for_real=args.send, synthetic=args.synthetic, tier=args.tier,
                 verbose=args.verbose))
