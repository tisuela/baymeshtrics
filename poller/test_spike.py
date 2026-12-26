#!/usr/bin/env python3
"""Offline tests for the AMP remote-write spike. No network, no AWS.

    python3 -m unittest test_spike -v

Cross-validation tests use botocore / cramjam / protobuf when installed
(pip install botocore cramjam protobuf) and skip otherwise — the
production code itself is stdlib-only.
"""
import io
import json
import os
import re
import socket
import sys
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import poller
import prompb
import sigv4
import snappy_min

SERIES = [
    ({"__name__": "baymesh_active_nodes", "window": "1d"}, 875.0, 1766000000000),
    ({"__name__": "baymesh_avg_gateways_per_packet", "channel": "all",
      "window": "1h"}, 12.46, 1766000000000),
    ({"__name__": "baymesh_nodes_by_firmware", "window": "1d",
      "firmware": "2.7.15"}, 300.0, 1766000000000),
    ({"__name__": "baymesh_top_sender_share", "rank": "top10",
      "window": "1d"}, 0.1234, 1766000000000),
    ({"__name__": "negative_and_zero", "x": "y"}, -0.0, 1),
]


class TestPrompb(unittest.TestCase):
    def test_round_trip(self):
        decoded = prompb.decode_write_request(prompb.encode_write_request(SERIES))
        self.assertEqual(
            sorted((tuple(sorted(l.items())), v, ts) for l, v, ts in decoded),
            sorted((tuple(sorted(l.items())), v, ts) for l, v, ts in SERIES))

    def test_labels_sorted_name_first(self):
        buf = prompb.encode_write_request(
            [({"window": "1d", "__name__": "m"}, 1.0, 5)])
        (labels, _v, _ts), = prompb.decode_write_request(buf)
        self.assertEqual(list(labels), ["__name__", "window"])


class TestSnappy(unittest.TestCase):
    def test_round_trip_sizes(self):
        for n in (0, 1, 59, 60, 61, 255, 256, 257, 65535, 65536, 70000):
            data = bytes((i * 37) % 256 for i in range(n))
            self.assertEqual(snappy_min.decompress(snappy_min.compress(data)), data,
                             f"size {n}")

    def test_decompress_with_copies(self):
        # Hand-built stream: literal "abc" then copy1 len=6 offset=3 -> "abcabcabc"
        stream = bytes([9, (2 << 2), ord('a'), ord('b'), ord('c'),
                        ((6 - 4) << 2) | 1, 3])
        self.assertEqual(snappy_min.decompress(stream), b"abcabcabc")


class TestSigV4(unittest.TestCase):
    def test_aws_documented_example(self):
        # AWS SigV4 docs worked example (IAM ListUsers) — known-good signature.
        headers = sigv4.sign_request(
            "GET",
            "https://iam.amazonaws.com/?Action=ListUsers&Version=2010-05-08",
            b"",
            access_key="AKIDEXAMPLE",
            secret_key="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
            region="us-east-1", service="iam",
            now=datetime(2015, 8, 30, 12, 36, 0, tzinfo=timezone.utc))
        # Our signer also signs x-amz-date, so signature differs from the docs
        # example (which signs host only). Assert structure; exact-match is
        # proven against botocore below.
        self.assertIn("Credential=AKIDEXAMPLE/20150830/us-east-1/iam/aws4_request",
                      headers["Authorization"])
        self.assertIn("SignedHeaders=host;x-amz-date", headers["Authorization"])


NOW_MS = 1766000000000
NOW_S = NOW_MS / 1000
H = 3600


def _gw(node_id, hours_ago):
    return {"node_id": node_id, "last_seen_us": int((NOW_S - hours_ago * H) * 1e6)}


# Canned API payloads; shapes probed live 2026-12-26.
FIXTURES = {
    poller.ENDPOINTS["stats_count_1h"][1]: {"total_packets": 634, "total_seen": 8791},
    poller.ENDPOINTS["gateways"][1]: {"nodes": [
        _gw(0xA1, 0.1), _gw(0xA2, 30), _gw(0xA3, 50), _gw(0xA4, 24 * 6), _gw(0xA5, 24 * 7.5),
        {"node_id": 0xA6, "last_seen_us": None},
        _gw(0xA7, 24 * 9)]},                        # outside the 8-day roster: filtered here
    poller.ENDPOINTS["gateway_facets_7d"][1]: {"total": 154, "facets": {
        "role": [{"value": "CLIENT", "count": 100}],
        "firmware": [
            {"value": None, "count": 105},
            {"value": "2.7.26.54e0d8d", "count": 17},
            {"value": "2.7.15.567b8ea", "count": 13},
            {"value": "2.8.3.65961e2", "count": 3},
            {"value": "2.6.11.60ec05e", "count": 2},
            {"value": "2.7.16.a597230", "count": 2},
            {"value": "2.7.24.472b14c", "count": 2},
            {"value": "2.8.0", "count": 2},
            {"value": "2.6.4.b89355f", "count": 1},
            {"value": "2.7.10.94d4bdf", "count": 1},
            {"value": "2.7.15", "count": 1},            # merges with 2.7.15.567b8ea
            {"value": "2.7.20.6658ec2", "count": 1},
            {"value": "1.3.48", "count": 1},
            {"value": "weird-build", "count": 1},
        ]}},
    poller.ENDPOINTS["edges"][1]: {"edges": [
        {"from": 1, "to": 2, "type": "neighbor"},
        {"from": 2, "to": 1, "type": "neighbor"},      # reverse duplicate
        {"from": 2, "to": 3, "type": "neighbor"},
        {"from": 1, "to": 3, "type": "traceroute"},
        {"from": 1, "to": 2, "type": "traceroute"},    # same pair, other type
        {"from": 4, "to": 4, "type": "neighbor"},      # self-loop ignored
    ]},
    poller.ENDPOINTS["stats_count_1d"][1]: {"total_packets": 15875, "total_seen": 218869},
    poller.ENDPOINTS["stats_top_1d"][1]: {"total": 920, "nodes": [
        # sorted by seen desc, like the real API; sent order differs
        {"node_id": 100 + i, "long_name": f"N{i}", "sent": 50 + (i * 7) % 40,
         "seen": 4000 - i * 30, "avg": 1.0} for i in range(100)]},
}


def fake_fetch(path):
    return FIXTURES[path], 0.01


def build(tier="all", fetcher=fake_fetch):
    return poller.build_metrics(NOW_MS, tier=tier, fetcher=fetcher, pause=lambda s: None)


def by_name(series):
    out = {}
    for labels, value, _ts in series:
        out.setdefault(labels["__name__"], []).append((labels, value))
    return out


def _read(*parts):
    with open(os.path.join(HERE, *parts), encoding="utf-8") as f:
        return f.read()


class TestMetricsBuilder(unittest.TestCase):
    def test_full_build_round_trips(self):
        series, report = build()
        self.assertEqual(report["avg_gateways_per_packet_1h"], round(8791 / 634, 2))
        _url, _h, body, stats = poller.build_signed_request(
            series, "ws-test", "us-west-2", "AKIDEXAMPLE", "secret")
        poller.round_trip_check(series, body)
        self.assertEqual(stats["series"], len(series))

    def test_every_series_registered_and_job_labelled(self):
        series, _ = build()
        for labels, _v, _ts in series:
            self.assertIn(labels["__name__"], poller.METRICS)
            self.assertEqual(labels["job"], "baymesh-poller")

    def test_dropped_duplicate_metrics_are_gone(self):
        names = {l["__name__"] for l, _, _ in build()[0]}
        for dup in ("baymesh_active_nodes", "baymesh_nodes_by_role", "baymesh_nodes_by_hw_model",
                    "baymesh_nodes_by_channel", "baymesh_nodes_by_firmware",
                    "baymesh_packets_last_day", "baymesh_observations_last_day",
                    "baymesh_observations_last_hour"):
            self.assertNotIn(dup, names)
        # packets_last_hour stays, but only all-channel (alert input)
        pk = by_name(build()[0])["baymesh_packets_last_hour"]
        self.assertEqual([set(l) - {"__name__", "job"} for l, _ in pk], [set()])

    def test_no_location_series_or_labels(self):
        loc = ("lat", "lon", "long", "position", "altitude", "coord", "geo", "location")
        for labels, _v, _ts in build()[0]:
            for k, v in labels.items():
                text = (k + " " + (v if k == "__name__" else "")).lower()
                self.assertFalse(any(w in text for w in loc), f"location-ish label {k}={v}")

    def test_tiers_fetch_only_their_endpoints(self):
        for tier in ("fast", "hourly"):
            called = []

            def rec(path, called=called):
                called.append(path)
                return fake_fetch(path)
            build(tier, rec)
            expected = [p for t, p in poller.ENDPOINTS.values() if t == tier]
            self.assertEqual(called, expected, tier)

    def test_request_paths_are_polite(self):
        for name, (_tier, path) in poller.ENDPOINTS.items():
            if path.startswith("/api/nodes?"):
                self.assertIn("fields=", path, name)
                self.assertNotRegex(path, r"last_lat|last_long|altitude|long_name|short_name")
            self.assertNotRegex(path, r"^/api/stats\?(.*&)?node=", "broken node mode")
            self.assertFalse(path.startswith("/api/snapshots"), "Meshview already charts these")

    def test_gateway_series(self):
        gws = by_name(build("fast")[0])
        last_seen = {l["gateway"]: (l["node_id"], v)
                     for l, v in gws["baymesh_gateway_last_seen_timestamp_seconds"]}
        self.assertEqual(set(last_seen), {"!000000a1", "!000000a2", "!000000a3",
                                          "!000000a4", "!000000a5"})   # null + >8d skipped
        self.assertEqual(last_seen["!000000a3"][0], str(0xA3))
        self.assertAlmostEqual(last_seen["!000000a3"][1], NOW_S - 50 * H, places=3)
        self.assertEqual(gws["baymesh_gateways_tracked"][0][1], 5)
        self.assertEqual(gws["baymesh_gateway_series_dropped"][0][1], 0)
        _, report = build("fast")
        self.assertEqual(report["gateways_silent_48h_7d"], 2)   # 50h and 6d

    def test_gateway_cap_drops_longest_silent(self):
        many = {"nodes": [_gw(i, i * 0.1) for i in range(poller.GATEWAY_MAX_SERIES + 40)]}

        def f(path):
            return (many, 0.01) if path == poller.ENDPOINTS["gateways"][1] else fake_fetch(path)
        gws = by_name(build("fast", f)[0])
        kept = gws["baymesh_gateway_last_seen_timestamp_seconds"]
        self.assertEqual(len(kept), poller.GATEWAY_MAX_SERIES)
        self.assertEqual(gws["baymesh_gateway_series_dropped"][0][1], 40)
        self.assertEqual(gws["baymesh_gateways_tracked"][0][1], poller.GATEWAY_MAX_SERIES + 40)
        oldest_kept = min(v for _, v in kept)
        self.assertAlmostEqual(oldest_kept, NOW_S - (poller.GATEWAY_MAX_SERIES - 1) * 0.1 * H, places=2)

    def test_firmware_buckets(self):
        fw = by_name(build("hourly")[0])
        patch = {l["version"]: v for l, v in fw["baymesh_gateway_firmware_nodes"]}
        minor = {l["minor"]: v for l, v in fw["baymesh_gateway_firmware_minor_nodes"]}
        self.assertEqual(patch["2.7.15"], 14)            # hash stripped, merged
        self.assertEqual(patch["unknown"], 105)
        self.assertLessEqual(len(patch), poller.FIRMWARE_VERSION_CAP + 2)
        self.assertEqual(sum(patch.values()), sum(minor.values()))
        self.assertEqual(sum(patch.values()), 105 + 17 + 14 + 3 + 2 + 2 + 2 + 2 + 1 + 1 + 1 + 1 + 1)
        self.assertEqual(minor["2.7"], 17 + 14 + 2 + 2 + 1 + 1)
        self.assertEqual(minor["2.8"], 5)
        self.assertEqual(minor["2.6"], 3)
        self.assertEqual(minor["1.3"], 1)                # 4 lines == cap: no folding yet
        self.assertEqual(minor["other"], 1)              # only the unparseable "weird-build"
        self.assertTrue(all(not k[0].isalpha() or k in ("other", "unknown") for k in patch))

    def test_firmware_minor_tail_folds_into_other(self):
        fv = [{"value": f"2.{i}.0", "count": 10 - i} for i in range(7)] + [{"value": None, "count": 3}]
        _patch, minor = poller._firmware_buckets(fv)
        self.assertEqual(len([k for k in minor if k not in ("other", "unknown")]),
                         poller.FIRMWARE_MINOR_CAP)
        self.assertEqual(minor["other"], sum(10 - i for i in range(poller.FIRMWARE_MINOR_CAP, 7)))
        self.assertEqual(minor["unknown"], 3)

    def test_degree_dedupes_undirected_pairs(self):
        top = by_name(build("hourly")[0])
        edges = {l["type"]: v for l, v in top["baymesh_edges"]}
        self.assertEqual(edges, {"neighbor": 2, "traceroute": 2, "all": 3})
        deg = {(l["type"], l["quantile"]): v for l, v in top["baymesh_node_degree"]}
        self.assertEqual(deg[("neighbor", "max")], 2)    # node 2: {1,3}; dup 2->1 not counted
        self.assertEqual(deg[("all", "max")], 2)
        self.assertEqual(deg[("traceroute", "p50")], 1)
        nodes = {l["type"]: v for l, v in top["baymesh_edge_nodes"]}
        self.assertEqual(nodes, {"neighbor": 3, "traceroute": 3, "all": 3})

    def test_talker_share(self):
        top = by_name(build("hourly")[0])
        share = {(l["basis"], l["rank"]): v for l, v in top["baymesh_talker_share"]}
        nodes = FIXTURES[poller.ENDPOINTS["stats_top_1d"][1]]["nodes"]
        self.assertAlmostEqual(share[("observations", "top10")],
                               sum(n["seen"] for n in nodes[:10]) / 218869)
        top_sent = sorted((n["sent"] for n in nodes), reverse=True)
        self.assertAlmostEqual(share[("packets", "top10")], sum(top_sent[:10]) / 15875)
        self.assertEqual(len(share), 2 * len(poller.TALKER_RANKS))
        # labels carry ranks, never node identities
        for l, _ in top["baymesh_talker_share"]:
            self.assertEqual(set(l), {"__name__", "job", "basis", "rank"})

    def test_endpoint_failure_degrades(self):
        def flaky(path):
            if "edges" in path:
                raise TimeoutError("boom")
            return fake_fetch(path)
        series, _ = build(fetcher=flaky)
        ups = {l["endpoint"]: v for l, v, _ in series if l["__name__"] == "baymesh_poller_up"}
        self.assertEqual(ups["edges"], 0.0)
        self.assertEqual(ups["gateway_facets_7d"], 1.0)
        self.assertEqual(ups["stats_top_1d"], 1.0)       # later endpoints still polled
        self.assertFalse(any(l["__name__"] == "baymesh_node_degree" for l, _, _ in series))

    def test_meshview_5xx_skips_rest_of_run(self):
        called = []

        def down(path):
            called.append(path)
            raise poller.MeshviewUnavailable("HTTP 503")
        series, _ = build(fetcher=down)
        self.assertEqual(len(called), 1)                 # stopped after first 5xx
        ups = {l["endpoint"]: v for l, v, _ in series if l["__name__"] == "baymesh_poller_up"}
        self.assertEqual(set(ups), set(poller.ENDPOINTS))
        self.assertTrue(all(v == 0 for v in ups.values()))

    def test_slow_top_skipped_without_denominator(self):
        called = []

        def f(path):
            called.append(path)
            if path == poller.ENDPOINTS["stats_count_1d"][1]:
                raise ValueError("bad json")
            return fake_fetch(path)
        series, _ = build("hourly", f)
        self.assertNotIn(poller.ENDPOINTS["stats_top_1d"][1], called)
        ups = {l["endpoint"]: v for l, v, _ in series if l["__name__"] == "baymesh_poller_up"}
        self.assertEqual(ups["stats_top_1d"], 0.0)


class TestBudget(unittest.TestCase):
    def test_worst_case_within_budget(self):
        total, detail = poller.monthly_sample_budget()
        self.assertLessEqual(total, poller.SAMPLE_BUDGET_PER_MONTH)
        self.assertLess(total, poller.AMP_FREE_SAMPLES_PER_MONTH * 0.05)
        self.assertEqual(set(detail), set(poller.METRICS))

    def test_registry_series_counts_cover_actual_build(self):
        counts = {}
        for labels, _v, _ts in build()[0]:
            counts[labels["__name__"]] = counts.get(labels["__name__"], 0) + 1
        for name, n in counts.items():
            self.assertLessEqual(n, poller.METRICS[name][1], name)

    def test_worst_case_series_under_amp_label_set_limit(self):
        worst = sum(n for _t, n, _h in poller.METRICS.values())
        tf = _read("terraform", "main.tf")
        limit = int(re.search(r"max_series\s*=\s*(\d+)", tf).group(1))
        self.assertLess(worst * 1.5, limit + 1, "keep headroom under the AMP label-set limit")
        self.assertLess(limit, 1000)


class _Resp:
    def __init__(self, body):
        self._b = body

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(code, retry_after=None):
    from email.message import Message
    h = Message()
    if retry_after is not None:
        h["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError("https://x", code, "err", h, io.BytesIO(b""))


class TestPoliteFetch(unittest.TestCase):
    def run_fetch(self, outcomes, **kw):
        calls, sleeps = [], []

        def opener(req, timeout):
            calls.append((req, timeout))
            o = outcomes[len(calls) - 1]
            if isinstance(o, BaseException):
                raise o
            return _Resp(o)
        result = poller.fetch_json("/api/x", opener=opener, sleep=sleeps.append, **kw)
        return result, calls, sleeps

    def test_headers_and_timeout(self):
        (data, _), calls, _ = self.run_fetch([b'{"ok": 1}'])
        self.assertEqual(data, {"ok": 1})
        req, timeout = calls[0]
        self.assertEqual(timeout, poller.FETCH_TIMEOUT_S)
        ua = req.get_header("User-agent")
        self.assertTrue(ua.startswith("baymesh-health-poller/"))
        self.assertIn("meshview.bayme.sh", ua)
        self.assertNotRegex(ua, r"@[A-Za-z0-9-]+\.[a-z]{2,}", "no email in default UA")

    def test_5xx_backoff_then_success(self):
        (data, _), calls, sleeps = self.run_fetch([_http_error(502), _http_error(503), b"{}"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(sleeps), 2)
        self.assertGreaterEqual(sleeps[0], poller.BACKOFF_BASE_S)
        self.assertGreaterEqual(sleeps[1], poller.BACKOFF_BASE_S * 2)   # exponential

    def test_retry_after_honoured_and_capped(self):
        _, _, sleeps = self.run_fetch([_http_error(429, 7), _http_error(503, 9999), b"{}"])
        self.assertEqual(sleeps, [7.0, poller.RETRY_AFTER_CAP_S])

    def test_gives_up_with_meshview_unavailable(self):
        with self.assertRaises(poller.MeshviewUnavailable):
            self.run_fetch([_http_error(500)] * (poller.MAX_RETRIES + 1))

    def test_4xx_not_retried(self):
        with self.assertRaises(urllib.error.HTTPError):
            self.run_fetch([_http_error(400), b"{}"])

    def test_timeout_not_retried(self):
        with self.assertRaises(socket.timeout):
            self.run_fetch([socket.timeout("slow"), b"{}"])

    def test_deadline_stops_retries(self):
        t = [100.0]
        with self.assertRaises(poller.MeshviewUnavailable):
            self.run_fetch([_http_error(503), b"{}"], deadline=110.0, clock=lambda: t[0])


class TestQueryEncoding(unittest.TestCase):
    """AWS SigV4 needs the query string in canonical form (RFC 3986, %XX
    uppercase, only A-Za-z0-9-_.~ unescaped). botocore signs a pre-built URL
    as-is, so the botocore cross-check can't catch bad encoding: check it here."""

    def test_query_string_is_aws_canonical(self):
        from unittest import mock
        captured = {}

        def fake_urlopen(req, timeout):
            captured["url"] = req.full_url
            raise urllib.error.HTTPError(req.full_url, 418, "x", None, io.BytesIO(b""))
        expr = 'sum by (type) (last_over_time(baymesh_edges{job="baymesh-poller"}[75m])) / 2 + 1 ~ !'
        with mock.patch.object(poller.urllib.request, "urlopen", fake_urlopen):
            poller.query_amp(expr, "ws-1", "us-west-2", "AKIDEXAMPLE", "secret")
        qs = captured["url"].split("?", 1)[1]
        self.assertRegex(qs, r"^query=(?:[A-Za-z0-9\-_.~]|%[0-9A-F]{2})+$")
        self.assertEqual(urllib.parse.unquote(qs[len("query="):]), expr)


class TestLambdaHandler(unittest.TestCase):
    def test_tier_from_event_and_deadline(self):
        seen = {}
        orig = poller.run

        def fake_run(**kw):
            seen.update(kw)
            return 0

        class Ctx:
            def get_remaining_time_in_millis(self):
                return 120000
        poller.run = fake_run
        try:
            self.assertEqual(poller.lambda_handler({"tier": "hourly"}, Ctx())["tier"], "hourly")
            self.assertEqual(seen["tier"], "hourly")
            self.assertTrue(seen["send_for_real"])
            self.assertIsNotNone(seen["deadline"])
            with self.assertRaises(ValueError):
                poller.lambda_handler({"tier": "all"}, None)   # "all" is CLI-only
        finally:
            poller.run = orig


class TestArtifactsConsistent(unittest.TestCase):
    """Dashboard + rules only reference metrics the poller emits (or rules record)."""

    def _names(self, text):
        return set(re.findall(r"\bbaymesh[_:][A-Za-z0-9_:]+", text))

    def test_rules_and_dashboard_reference_known_metrics(self):
        rules = _read("alerts", "rules.yml")
        recorded = set(re.findall(r"record:\s*(\S+)", rules))
        known = set(poller.METRICS) | recorded
        dash = _read("grafana", "baymesh-derived-health.json")
        for label, text in (("rules", rules), ("dashboard", dash)):
            exprs = "\n".join(re.findall(r'"expr":\s*"((?:[^"\\]|\\.)*)"', text)) if label == "dashboard" \
                else "\n".join(l for l in text.splitlines() if not l.strip().startswith("#"))
            unknown = {n for n in self._names(exprs) if n not in known}
            self.assertFalse(unknown, f"{label} references unknown metrics {unknown}")

    def test_dashboard_json_is_fresh_and_valid(self):
        sys.path.insert(0, os.path.join(HERE, "grafana"))
        import build_dashboard
        on_disk = _read("grafana", "baymesh-derived-health.json")
        self.assertEqual(on_disk, build_dashboard.render(), "run grafana/build_dashboard.py")
        dash = json.loads(on_disk)
        ids = [p["id"] for p in dash["panels"]]
        self.assertEqual(len(ids), len(set(ids)))
        cells = set()
        for p in dash["panels"]:
            g = p["gridPos"]
            self.assertLessEqual(g["x"] + g["w"], 24)
            for x in range(g["x"], g["x"] + g["w"]):
                for y in range(g["y"], g["y"] + g["h"]):
                    self.assertNotIn((x, y), cells, f"panel {p['title']} overlaps")
                    cells.add((x, y))
        # the duplicate-of-Meshview raw volume series is never charted on its own
        for p in dash["panels"]:
            for t in p.get("targets", []):
                self.assertNotIn("baymesh_packets_last_hour{", t["expr"])

    def test_raw_selectors_wrapped_for_staleness(self):
        """Raw series are written every 15m/1h; a bare selector would be stale 2/3 of the time."""
        rules = _read("alerts", "rules.yml")
        dash = json.loads(_read("grafana", "baymesh-derived-health.json"))
        exprs = [t["expr"] for p in dash["panels"] for t in p.get("targets", [])]
        exprs += re.findall(r"expr:\s*\|?\s*\n?((?:.*\n)*?)\s*(?:for|labels|- record|- alert):", rules)
        self.assertGreaterEqual(len(exprs), 25, "expression extraction broke; test would be vacuous")
        for e in exprs:
            for m in re.finditer(r"\bbaymesh_[a-z_]+\{[^}]*\}(\[[^\]]+\])?", e):
                before = e[:m.start()].rstrip()
                ok = before.endswith(("last_over_time(", "absent_over_time(", "avg_over_time("))
                self.assertTrue(ok, f"bare raw selector {m.group(0)!r} in: {e.strip()[:120]}")

    def test_alertmanager_template_renders(self):
        tpl = _read("alerts", "alertmanager.yml.tftpl")
        self.assertEqual(sorted(set(re.findall(r"\$\{(\w+)\}", tpl))), ["region", "topic_arn"])
        self.assertNotIn("%{", tpl)
        self.assertIn("sns_configs", tpl)


# ------------------------------------------- cross-validation (optional) ---

try:
    import cramjam
    HAS_CRAMJAM = True
except ImportError:
    HAS_CRAMJAM = False

try:
    import botocore  # noqa: F401
    HAS_BOTOCORE = True
except ImportError:
    HAS_BOTOCORE = False

try:
    import google.protobuf  # noqa: F401
    HAS_PROTOBUF = True
except ImportError:
    HAS_PROTOBUF = False


@unittest.skipUnless(HAS_CRAMJAM, "cramjam not installed")
class TestSnappyVsCramjam(unittest.TestCase):
    def test_interop_both_directions(self):
        data = prompb.encode_write_request(SERIES) * 20  # repetitive, forces copies
        # ours -> cramjam
        self.assertEqual(bytes(cramjam.snappy.decompress_raw(snappy_min.compress(data))),
                         data)
        # cramjam (real compressor, emits copies) -> ours
        self.assertEqual(snappy_min.decompress(bytes(cramjam.snappy.compress_raw(data))),
                         data)


@unittest.skipUnless(HAS_PROTOBUF, "protobuf not installed")
class TestPrompbVsProtobuf(unittest.TestCase):
    def test_real_protobuf_parses_our_bytes(self):
        from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

        fdp = descriptor_pb2.FileDescriptorProto(name="prompb.proto", package="prompb",
                                                 syntax="proto3")

        def msg(name, fields):
            m = fdp.message_type.add(name=name)
            for fname, num, ftype, label, type_name in fields:
                f = m.field.add(name=fname, number=num, type=ftype, label=label)
                if type_name:
                    f.type_name = type_name
            return m

        R, O = 3, 1  # LABEL_REPEATED, LABEL_OPTIONAL
        S, D, I64, M = 9, 1, 3, 11  # TYPE_STRING/DOUBLE/INT64/MESSAGE
        msg("Label", [("name", 1, S, O, None), ("value", 2, S, O, None)])
        msg("Sample", [("value", 1, D, O, None), ("timestamp", 2, I64, O, None)])
        msg("TimeSeries", [("labels", 1, M, R, ".prompb.Label"),
                           ("samples", 2, M, R, ".prompb.Sample")])
        msg("WriteRequest", [("timeseries", 1, M, R, ".prompb.TimeSeries")])

        pool = descriptor_pool.DescriptorPool()
        pool.Add(fdp)
        cls = message_factory.GetMessageClass(pool.FindMessageTypeByName("prompb.WriteRequest"))
        parsed = cls.FromString(prompb.encode_write_request(SERIES))
        self.assertEqual(len(parsed.timeseries), len(SERIES))
        first = {l.name: l.value for l in parsed.timeseries[0].labels}
        self.assertEqual(first["__name__"], "baymesh_active_nodes")
        self.assertEqual(parsed.timeseries[0].samples[0].value, 875.0)
        self.assertEqual(parsed.timeseries[0].samples[0].timestamp, 1766000000000)


@unittest.skipUnless(HAS_BOTOCORE, "botocore not installed")
class TestSigV4VsBotocore(unittest.TestCase):
    def test_identical_signature(self):
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        from botocore.credentials import Credentials

        url = poller.amp_url("ws-1234", "us-west-2")
        body = snappy_min.compress(prompb.encode_write_request(SERIES))
        now = datetime(2026, 12, 22, 21, 12, 0, tzinfo=timezone.utc)

        ours = sigv4.sign_request(
            "POST", url, body, access_key="AKIDEXAMPLE",
            secret_key="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
            session_token="FQoGZXIvYXdzEXAMPLETOKEN",
            region="us-west-2", service="aps", now=now)

        req = AWSRequest(method="POST", url=url, data=body)
        # Pin botocore's clock to the same instant:
        import botocore.auth as auth_mod
        orig = auth_mod.get_current_datetime
        try:
            auth_mod.get_current_datetime = lambda: now
            SigV4Auth(Credentials("AKIDEXAMPLE",
                                  "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
                                  "FQoGZXIvYXdzEXAMPLETOKEN"),
                      "aps", "us-west-2").add_auth(req)
        finally:
            auth_mod.get_current_datetime = orig

        self.assertEqual(ours["Authorization"], req.headers["Authorization"])
        self.assertEqual(ours["X-Amz-Date"], req.headers["X-Amz-Date"])

    def test_identical_signature_query_get(self):
        """--query signs a GET whose query string needs AWS canonical encoding."""
        from unittest import mock
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        from botocore.credentials import Credentials
        import botocore.auth as auth_mod

        now = datetime(2026, 12, 26, 4, 0, 0, tzinfo=timezone.utc)
        captured = {}

        def fake_urlopen(req, timeout):
            captured["url"], captured["headers"] = req.full_url, dict(req.header_items())
            raise urllib.error.HTTPError(req.full_url, 418, "x", None, io.BytesIO(b""))
        expr = 'sum by (type) (last_over_time(baymesh_edges{job="baymesh-poller"}[75m])) / 2 + 1'
        with mock.patch.object(poller.urllib.request, "urlopen", fake_urlopen), \
                mock.patch.object(sigv4, "datetime", mock.Mock(now=lambda tz: now)):
            poller.query_amp(expr, "ws-1234", "us-west-2", "AKIDEXAMPLE",
                             "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
        req = AWSRequest(method="GET", url=captured["url"])
        orig = auth_mod.get_current_datetime
        try:
            auth_mod.get_current_datetime = lambda: now
            SigV4Auth(Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"),
                      "aps", "us-west-2").add_auth(req)
        finally:
            auth_mod.get_current_datetime = orig
        self.assertEqual(captured["headers"]["Authorization"], req.headers["Authorization"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
