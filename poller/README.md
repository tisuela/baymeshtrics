# Poller: derived mesh health → AMP

A stdlib-only Python poller. It reads the public
[Meshview API](https://meshview.bayme.sh/api.html), computes **derived** health
metrics that Meshview doesn't chart, and remote-writes them to Amazon Managed
Service for Prometheus (AMP). AMP ruler alerts go to SNS, and there's a Grafana
dashboard over the derived series.

It feeds [baymeshtrics.tisuela.com](https://baymeshtrics.tisuela.com), whose code
is at the root of this repo. It has been running on AWS Lambda since 2026-12-26.

Nothing account-specific is tracked. Terraform state is in a private, versioned
S3 bucket. The bucket name and other account values are in
`terraform/backend.hcl` and `terraform/terraform.tfvars`, both gitignored. Keep
it that way: **Terraform state contains your account number**.

## What Meshview already does

**Meshview already has, so we don't rebuild it:**
- `/stats`: daily snapshot history (packets, nodes, gateways); hourly packets
  (all ports and text); 24h packet types; current breakdowns by hardware, role
  and channel; gateway channel/role/firmware breakdowns; top text senders;
  highest routers.
- `/top`: a per-node table of sent/seen/avg.
- `/reliability`: an on-demand report of which gateways heard a chosen node's
  last N packets.
- `/api/snapshots/daily`: `node_count`, `packet_count`, `gateway_count` per
  day. Meshview's DB cleanup is disabled, so the history is long.

**Other BayMesh properties I checked:**
- **meshyview** / **meShQL** (`meshql.bayme.sh`): a "top gateways" leaderboard.
  meShQL's Prometheus metrics are internal API-ops telemetry only (HTTP
  requests, DB time, cache hits), and `/metrics` is blocked externally.
- **RATM** Discord bot: message bridging and moderation.
- **bayme.sh docs** and the **`baymesh` GitHub org**, including the DNS zone
  (no `grafana`/`status`/`alerts` hosts).

**Verdict:** I found no published long-term derived trends and no
gateway-silence alerting anywhere, so the novel slice below doesn't duplicate
existing BayMesh tooling.

## Plan

### Left out (Meshview already has it)

| Not collected | Already in Meshview as |
|---|---|
| `baymesh_active_nodes{window=1d,7d}` | snapshot `node_count`; node list filters |
| `baymesh_nodes_by_role / _hw_model / _channel` | `/stats` breakdown charts |
| `baymesh_nodes_by_firmware` (all nodes) | not useful: 96% of nodes have `firmware: null` (below) |
| `baymesh_packets_last_hour{channel=<top2>,other}`, `baymesh_observations_*` | `/stats` hourly charts (with channel filter) |
| `baymesh_packets_last_day` | snapshot `packet_count` |

### Collected (derived; not charted elsewhere)

| Metric | Labels (all capped) | What it answers |
|---|---|---|
| `baymesh_avg_gateways_per_packet` | `window` = 1h \| 1d | Is uplink redundancy rising or falling? |
| `baymesh_node_degree` | `type` = neighbor \| traceroute \| all; `quantile` = p50 \| p90 \| p99 \| max | Is the topology thinning? Is the traceroute "backbone" concentrating? |
| `baymesh_edges`, `baymesh_edge_nodes` | `type` | Graph size: context for the degree trend |
| `baymesh_gateway_firmware_nodes` | `version`: top 8 patch releases + `other` + `unknown` | Firmware adoption among gateways |
| `baymesh_gateway_firmware_minor_nodes` | `minor`: top 4 + `other` + `unknown` | Firmware line mix (2.6 / 2.7 / 2.8) |
| `baymesh_talker_share` | `basis` = observations \| packets; `rank` = top1 \| top5 \| top10 | Talker concentration. **No node IDs**, only rank buckets |
| `baymesh_gateway_last_seen_timestamp_seconds` | `gateway` (!hex), `node_id`; ≤250, 8-day roster | Input to the **gateway silent >48h** alert |
| `baymesh_packets_last_hour` | none | Input to the **volume anomaly** alerts only (never charted raw) |
| `baymesh_gateways_tracked`, `baymesh_gateway_series_dropped` | none | Roster size; how many gateways overflowed the cap |
| `baymesh_poller_up`, `baymesh_poller_fetch_seconds` | `endpoint` (6) | Poller and Meshview health |

Every series carries `job="baymesh-poller"`. AMP enforces a **hard limit of
600 series** on that label set (`limits_per_label_set`), so a label bug can't
grow the bill. The worst case at the configured caps is 307 series; today it's
211.

What the live data showed, and how it shaped the design:
- **Firmware is known almost only for gateways.** 1,193 of 1,243 nodes active in
  the last 7 days report `firmware: null`, and 49 of the 50 with a version are
  MQTT gateways. So the honest metric is **gateway** firmware mix, measured on
  the ~49 of 154 gateways that report one. The dashboard shows that coverage
  next to the mix.
- **Edges repeat in both directions.** 27 neighbor pairs appeared as both A→B and
  B→A, so degree counts distinct undirected neighbours.
- **Top senders are ranked by observations.** `/api/stats/top` is sorted by
  `seen`, not `sent`. Observation share is exact; packet share is only a lower
  bound, and is labelled as one.
- **Meshview latency swings widely.** The identical gateway query took 0.9 s in
  one run, 6 s in another, and once timed out at 30 s. Without `fields=` it took
  33 s. The roster is therefore fetched with the cheapest query and filtered
  locally, the alert-critical call goes first, and alert rules tolerate two
  missed polls.

### Endpoints and cadence

| Tier | Schedule | Endpoint | Typical latency |
|---|---|---|---|
| fast | `cron(0/15 * * * ? *)` | `/api/nodes?is_mqtt_gateway=true&fields=last_seen_us` | 1–6 s |
| fast | | `/api/stats/count?period_type=hour&length=1` | 2–7 s |
| hourly | `cron(7 * * * ? *)` | `/api/nodes/facets?is_mqtt_gateway=true&days_active=7` | 1–3 s |
| hourly | | `/api/edges` | 1–3 s |
| hourly | | `/api/stats/count?period_type=day&length=1` | 4–5 s |
| hourly | | `/api/stats/top?period_type=day&length=1&limit=100&active=true` | ~17 s |

That's 2 requests every 15 min plus 4 per hour, about 290 requests/day.

Not used:
- `/api/stats?node=`: broken, always returns zeros.
- `/api/snapshots/daily`: Meshview already charts it.
- Any location field: `fields=` on `/api/nodes` asks for `last_seen_us` only,
  so names and positions are never downloaded, and a test asserts that no
  location-like metric or label exists.

**Politeness:**
- Descriptive User-Agent; set `POLLER_CONTACT` to add your contact.
- 30 s timeout.
- Sequential requests with a 0.5 s gap.
- Retries happen only on 5xx, 429 or connection reset: exponential backoff
  (2 s, 4 s plus jitter), honouring `Retry-After` up to 30 s, and never past
  the Lambda deadline.
- Timeouts and 4xx are never retried.
- After a final 5xx, the rest of that run is skipped.
- No Lambda async retries.

### Sample budget

`python3 poller.py --budget`: **778,320 samples/month worst case** (1.9% of
AMP's 40M free allowance). That's 250 gateways × 2,880 fast runs, plus 48
hourly series × 720 runs, plus the poller self-metrics.

At today's 156 gateways it's about **0.51M/month**, plus about 26k from the 3
recording rules. A test fails if the worst case ever passes 2.4M.

Verify the free tier applies to your account. Even at list price this is
roughly cents per month.

## Files

| File | What |
|---|---|
| `poller.py` | Fetching, derived metrics, remote-write, `--query`, CLI, Lambda handler |
| `prompb.py`, `snappy_min.py`, `sigv4.py` | Stdlib protobuf / Snappy / SigV4 |
| `test_spike.py` | 40 offline tests (4 cross-validate against botocore/protobuf/cramjam when installed) |
| `alerts/rules.yml` | AMP ruler: 3 recording rules, 6 alerts |
| `alerts/rules_test.yml` | `promtool test rules` cases at the real 15-min sample cadence |
| `alerts/alertmanager.yml.tftpl` | AMP Alertmanager → SNS (Terraform fills in the topic ARN) |
| `grafana/build_dashboard.py` → `grafana/baymesh-derived-health.json` | Dashboard generator and output |
| `terraform/main.tf`, `.terraform.lock.hcl` | Infra (provider pinned: aws 6.75.0, archive 2.8.1) |
| `validate.sh` | Every offline check in one go |

## Run the tests

```bash
cd poller
python3 -m unittest test_spike -v        # 40 tests; works on python3.9+ (Lambda uses 3.12)

# optional: cross-validate the hand-rolled codecs against the real libraries
python3 -m venv /tmp/bm-venv && /tmp/bm-venv/bin/pip install botocore cramjam protobuf
/tmp/bm-venv/bin/python -m unittest test_spike -v     # 40 run, 0 skipped

# everything: unit tests, dashboard freshness, promtool, amtool, terraform fmt/validate,
# and an offline plan (no AWS contact). Tools are optional; missing ones are skipped.
PROMTOOL=/path/to/promtool AMTOOL=/path/to/amtool ./validate.sh --plan
```

## Dry-run locally (live Meshview, sends nothing)

```bash
python3 poller.py --dry-run --tier fast -v     # what the 15-min Lambda run sends
python3 poller.py --dry-run --tier hourly -v   # what the hourly run sends
python3 poller.py --dry-run                    # both tiers
python3 poller.py --budget                     # worst-case samples/month
```

The dry-run fetches live data, builds and signs the request against a
placeholder workspace using AWS's published example key, round-trip-decodes the
payload, and prints it (signature redacted). Output from 2026-12-26:

```
--tier fast:   164 series (156 gateways tracked, 16 silent 48h-7d), 11.6 s
               packets_last_hour 633, avg_gateways_per_packet_1h 13.78
--tier hourly:  47 series, 26.5 s
               gateway firmware known 49/154: 2.7=38, 2.8=8, 2.6=3
               degree (all) p50/p90/max = 2/9/35; distinct pairs 534 (281 neighbor, 263 traceroute)
               top-10 share: observations 18.5%, packets >= 8.1%
```

## Deploy your own

Each step creates or changes AWS resources in your account.

**0. Checklist.** Compare with your own `terraform plan` before applying:
- [ ] `terraform plan` shows **17 to add**, **0 change / 0 destroy**: 1 more with
      `alert_email`, 3 more with `vercel_team_slug`, 1 more with `site_domain`.
- [ ] Retention is `retention_period_in_days = 365` on
      `aws_prometheus_workspace_configuration` (AMP's default is 150).
- [ ] The label-set limit is `job=baymesh-poller` → `max_series = 600`.
- [ ] The poller role has exactly `aps:RemoteWrite` on the workspace ARN, plus
      `logs:CreateLogStream`/`PutLogEvents` on its own log group. There are no
      managed policies.
- [ ] The SNS topic policy allows only `aps.amazonaws.com`, restricted by
      `aws:SourceArn` to this workspace and by `aws:SourceAccount`.
- [ ] Both EventBridge rules are **`DISABLED`** (`schedule_enabled = false`).
- [ ] The Lambda zip has exactly `poller.py prompb.py sigv4.py snappy_min.py`,
      from an explicit allowlist.
- [ ] Region `us-west-2`. Change `var.region` if you want another.

**1. Create the infra with schedules off.** Use your own AWS credentials (admin or similar):

```bash
cd poller/terraform
cp terraform.tfvars.example terraform.tfvars   # gitignored; fill in your values
cp backend.hcl.example backend.hcl             # gitignored; your state bucket
terraform init -backend-config=backend.hcl
terraform plan -out=tfplan            # check against the list above
terraform apply tfplan
```

State goes to an S3 bucket you create first: private, with versioning on.
Terraform locks it during each run with a lock file in the same bucket. To undo
a bad state write, restore an earlier version of `terraform/terraform.tfstate`.

**2. Do the first write from your machine.** The identity needs
`aps:RemoteWrite` (and `aps:QueryMetrics` for step 3) on the workspace. Your
admin credentials work. A scoped policy:

```json
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow",
  "Action": ["aps:RemoteWrite", "aps:QueryMetrics"],
  "Resource": "arn:aws:aps:us-west-2:<account-id>:workspace/<ws-id>"}]}
```

```bash
cd ..
export AMP_WORKSPACE_ID=$(terraform -chdir=terraform output -raw amp_workspace_id)
export AWS_REGION=us-west-2
eval "$(aws configure export-credentials --format env)"   # AWS CLI v2; or aws-vault exec / SSO env
python3 poller.py --send --tier fast      # expect: AMP responded HTTP 200
python3 poller.py --send --tier hourly    # expect: AMP responded HTTP 200
```

On failure, AMP returns a descriptive error body, which the poller prints:
- 403 means an IAM or workspace ARN problem.
- 400 means a payload or remote-write header problem.

**3. Verify the data landed.** See the PromQL below. Run it with
`python3 poller.py --query '<expr>'`, or in Grafana.

**4. Invoke the deployed Lambda once by hand:**

```bash
aws lambda invoke --function-name baymesh-poller --cli-binary-format raw-in-base64-out \
  --payload '{"tier":"hourly"}' /dev/stdout
aws logs tail /aws/lambda/baymesh-poller --since 10m
```

**5. Turn the schedules on.** Set `schedule_enabled = true` in `terraform.tfvars`, then run
`terraform plan -out=tfplan` (expect only the two `aws_cloudwatch_event_rule`
`state` values to change, DISABLED → ENABLED; stop if anything else shows up) and
`terraform apply tfplan`.

## PromQL to verify data landed

The poller writes every 15 min or hourly, and PromQL only looks back 5 min.
So these queries use `last_over_time(...)`, or a bare selector would show
nothing most of the time.

```promql
# right after steps 2 or 4: ~164 after a fast write, ~211 after both tiers
count(last_over_time({job="baymesh-poller"}[75m]))

# one row per metric, with series counts
count by (__name__) (last_over_time({job="baymesh-poller"}[75m]))

# headline values (compare with the dry-run output)
last_over_time(baymesh_avg_gateways_per_packet{job="baymesh-poller"}[75m])   # ~13.8
last_over_time(baymesh_gateways_tracked{job="baymesh-poller"}[20m])          # ~156
last_over_time(baymesh_node_degree{job="baymesh-poller",type="all"}[75m])

# every endpoint fetched OK (expect 1)
min(last_over_time(baymesh_poller_up{job="baymesh-poller"}[75m]))

# the ruler loaded rules.yml (recording rule exists within ~5 min of a fast write)
baymesh:packets_last_hour:latest

# alert state (pending/firing)
ALERTS{alertname=~"Baymesh.*"}
```

```bash
python3 poller.py --query 'count(last_over_time({job="baymesh-poller"}[75m]))'
```

## Public site (baymeshtrics)

The site at the root of this repo reads these metrics through a fixed set of
queries, cached for 10 minutes at Vercel's CDN.

AWS access comes from Vercel OIDC, so no stored keys. With
`vercel_team_slug` set in `terraform.tfvars`, Terraform
creates:
- an IAM OIDC provider for `oidc.vercel.com/<team>`
- role `baymeshtrics-site`, assumable only by
  `owner:<team>:project:baymeshtrics:environment:production`
- an inline policy allowing **only** `aps:QueryMetrics` on this workspace

Output `site_role_arn` goes into the Vercel project's `AWS_ROLE_ARN`
(Production). Set `vercel_team_slug = ""` to remove all three.

The domain is a CNAME in an existing Route 53 zone, set by
`site_domain`, `site_dns_zone` and `site_cname_target`. Terraform manages only
that one record, not the zone.

## Alerts (AMP ruler → Alertmanager → SNS)

| Alert | Fires when | Severity |
|---|---|---|
| `BaymeshGatewaySilent` | A gateway is unseen for over 48h, for 30 min. It **auto-resolves at 7 days**, and fires **only if we saw that gateway healthy** within the last 7 days, so gateways that were already silent don't page on day one. | warning |
| `BaymeshPacketVolumeLow` | Trailing-hour packets fall below 40% of the 7-day median, for 45 min. Needs at least 1 day of history and a median above 100. | warning |
| `BaymeshPacketVolumeHigh` | Trailing-hour packets exceed 3× the 7-day median, for 30 min. | warning |
| `BaymeshIngestStalled` | Meshview reports 0 packets/hour, for 30 min. | critical |
| `BaymeshPollerDown` | The poller writes nothing for 45 min (+15 min). Every other alert is blind while this one fires. | critical |
| `BaymeshMeshviewEndpointFailing` | An endpoint fails in more than 50% of polls over 3h. | warning |

How notifications are delivered:
- Alerts are grouped by alert name, so a mass outage arrives as **one** SNS
  message listing every gateway.
- Reminders repeat every 24h.
- `PollerDown` suppresses `EndpointFailing`.

`promtool test rules` covers:
- firing, not firing, and aging out
- the "never seen healthy" exclusion
- requiring history before volume alerts can fire
- staleness

Mutation checks confirmed the tests fail if the `last_over_time` wrapping or
the seen-healthy guard is removed.

To test the delivery path end to end once: temporarily add an alert
`BaymeshPipelineTest` with `expr: vector(1)` to `rules.yml`, apply, wait for the
email, then remove it.

## Grafana dashboard

**Local:** Grafana 13 from Homebrew, on your own machine only.

```bash
brew install grafana                 # once
grafana/local/run.sh start           # http://127.0.0.1:3000, opens on the dashboard
grafana/local/run.sh stop | status | logs
```

- Binds to `127.0.0.1` with anonymous **Viewer** access. Admin password:
  `grafana/local/data/admin-password`. Usage reporting and update checks are off.
- Data source: the `grafana-amazonprometheus-datasource` plugin (SigV4),
  provisioned from `grafana/local/provisioning/`. The endpoint comes from
  `terraform output`, or the last one used if Terraform isn't available.
- AWS auth uses a named profile from `~/.aws`: `BAYMESH_AWS_PROFILE`, else
  `AWS_PROFILE`, else `default`. Plugins don't inherit `AWS_*` env vars, so it
  must be a profile. When the session lapses, panels error until you sign in
  again (`aws login --profile <name>`).
- All state is in `grafana/local/data/` (gitignored). It doesn't start at login:
  run `start` again after a reboot.

**Elsewhere:** import `grafana/baymesh-derived-health.json` (Dashboards →
Import) and pick an Amazon Managed Service for Prometheus data source (the same
plugin), region `us-west-2`, URL from `terraform output amp_prometheus_endpoint`.
The data source's identity needs `aps:QueryMetrics`, `aps:GetSeries`,
`aps:GetLabels` and `aps:GetMetricMetadata`. Amazon Managed Grafana (billed per
user) is the step up if others need to see it.

Panel sections:
- alert status
- gateways per packet and the volume anomaly ratio
- degree percentiles and graph size (`$edge_type` picker)
- gateway firmware mix (line and release, with coverage)
- talker concentration
- the currently-silent-gateway table (links to Meshview), with a trend
- poller health

Raw volume, node counts and breakdowns are left to Meshview. To edit the
dashboard, change `build_dashboard.py` and re-run it; a test fails if the JSON
is stale.

## Limitations

- **The SNS delivery path hasn't been tested end to end.** Writes, queries and
  recording rules are confirmed working against live AMP.
- **Gateway "silence" is a proxy.** It uses Meshview's `last_seen_us` for the
  gateway *node*. On 2026-12-26, 135 gateways were "seen" within 24h, while
  the daily snapshot counted ~110 gateways that actually uploaded
  observations. So this alert means "Meshview stopped hearing of this
  gateway", not exactly "its MQTT uplink stopped".
- **Firmware mix covers ~1/3 of gateways** (those reporting a version), and
  almost no other nodes. Treat it as gateway firmware, not whole-mesh firmware.
- **Packet talker share is a lower bound**, as described above. Windows differ
  slightly: `stats/top` is anchored to the newest packet, while `stats/count`
  uses wall-clock time.
- **Gateways per packet counts observation rows**, and a gateway can report a
  packet twice. Read it as a trend.
- **The volume baseline is a non-seasonal 7-day median.** If a few weeks of
  data show a strong daily cycle, switch to a same-hour baseline.
- **The gateway roster is the full gateway list** (175 today), filtered to 8
  days locally and capped at 250 series. If the count ever passes 250, the
  longest-silent are dropped and counted in `baymesh_gateway_series_dropped`.
- **Gateway series are labelled by gateway ID** (a stable infrastructure
  roster, not rotating top talkers). AMP is private, and the public site
  only shows counts.
- **Snappy is literal-only**, so there's no compression: the fast-tier payload
  is ~23.5 KB per write. That's irrelevant at this cadence.
- **Timestamps are poll time**, not the end of the measurement window.
