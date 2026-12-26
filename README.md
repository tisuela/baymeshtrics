# 🌁 baymeshtrics 

**https://baymeshtrics.tisuela.com**

Public, read-only dashboard of **derived** health trends for the Bay Area
Meshtastic mesh: gateways per packet, traffic vs its 7-day median, node
degree, gateway firmware mix, talker concentration, and how many MQTT gateways
have gone quiet.

Data comes from the public [Meshview](https://meshview.bayme.sh/) API. A poller
([`poller/`](poller/)) reads it every 15 minutes and writes to Amazon Managed
Service for Prometheus (AMP). This site only reads from AMP. Meshview already
charts raw traffic, node counts and top senders, so this site doesn't.

Not an official BayMesh project. I just like Observability and playing around with claude :3

## What's in here

| Path | What |
|---|---|
| `src/`, `index.html` | The page: Vite, TypeScript, uPlot |
| `api/`, `lib/` | The one Vercel Function and its fixed list of queries |
| `poller/` | Python poller (standard library only) that runs on AWS Lambda |
| `poller/terraform/` | All the AWS infrastructure |
| `poller/alerts/`, `poller/grafana/` | Alert rules with tests, and a private Grafana dashboard |

No account IDs, workspace IDs or credentials are tracked. They live in gitignored
config files, in Terraform state in a private S3 bucket, and in Vercel's project
settings.

## How it works

```
browser ──> Vercel CDN ──(cache miss, ≤ ~6/h per range)──> /api/metrics ──SigV4──> AMP
            static page                                    Vercel Function
```

- **Fixed queries only.** `api/metrics.ts` runs the PromQL listed in
  `lib/queries.ts` and nothing else. The only input it accepts is
  `?range=7d|30d|90d|365d`. Any other query parameter gets a 400 before AMP is
  touched.
- **No per-node or location data.** Per-gateway series are only read inside
  `count()`, and the response keeps only allowlisted labels
  (`window, type, quantile, minor, rank, basis`). Tests enforce both.
- **Cached.** Responses carry `Vercel-CDN-Cache-Control: max-age=600,
  stale-while-revalidate=3600`, so AMP query load stays flat whatever the
  traffic: at most ~20 small queries per range every 10 minutes (~60 for the 1-year
  range, because AMP caps one query at 95 days). Errors are
  cached for 60 s so failures can't turn into a query storm.
- **No AWS keys.** In production the function exchanges its Vercel OIDC token
  for 1-hour credentials (`AssumeRoleWithWebIdentity`). The role trusts only
  `owner:<team>:project:baymeshtrics:environment:production` and allows only
  `aps:QueryMetrics` on the one workspace. Preview deployments can't assume it.
- **Frontend.** Vite + TypeScript + [uPlot](https://github.com/leeoniya/uPlot).
  It has light and dark palettes, a hover tooltip, a data table under every
  chart, and a strict CSP (`vercel.json`).

## Configuration (Vercel project env, Production)

| Variable | Value |
|---|---|
| `AMP_ENDPOINT` | `https://aps-workspaces.<region>.amazonaws.com/workspaces/<ws-id>/` |
| `AWS_ROLE_ARN` | ARN of the site role (Terraform output `site_role_arn`) |

Project settings: OIDC issuer mode **Team** (the default). Functions run in
`pdx1`, next to AMP in us-west-2.

## Develop

```bash
pnpm install
pnpm test            # vitest: request validation, label allowlist, query safety, SigV4, caching
pnpm build           # typecheck + production build

# Local dev against AMP with your own credentials (any identity with aps:QueryMetrics):
export AMP_ENDPOINT=https://aps-workspaces.us-west-2.amazonaws.com/workspaces/<ws-id>/
eval "$(aws configure export-credentials --profile <profile> --format env)"
pnpm dev             # http://localhost:5173, /api/metrics served by the same handler
```

## Adding a chart

1. Add the PromQL to `chartQueries()` in `lib/queries.ts`. Wrap raw selectors in
   `last_over_time(...)`: the poller writes every 15 or 60 minutes. Scope them to
   `job="baymesh-poller"`, and only read per-node series inside an aggregate.
2. If the series has a new label, add it to `PUBLIC_LABELS` deliberately.
3. Add the chart spec in `src/main.ts`. Assign colours by entity using slots
   1–8, never by rank.
4. Run `pnpm test`. The query-safety tests check the rules above.

## License

[MIT](LICENSE)
