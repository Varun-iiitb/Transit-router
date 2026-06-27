# Benchmarks

Throughput and latency of the routing engine and the HTTP API, plus the graph
size for the benchmarked city.

> **Two sets of numbers.** The **local** figures (engine micro-benchmark + the
> concurrency sweep) isolate the routing engine on a large 18×18 grid — they
> measure raw algorithm/server speed with no network in the way. The
> **[Deployed (Cloud Run)](#deployed-cloud-run)** figures are from a real first
> deployment to GCP (`us-central1`) and capture end-to-end, over-the-internet
> latency. Both use the same URL-driven generator ([`infra/loadtest.py`](infra/loadtest.py)).
> The Google-Maps cross-check is still not run here (no Maps API access) — see
> [Service-date validation](#service-date-validation).

## Environment

| | |
|---|---|
| Machine | Windows 11, 16 logical cores |
| Python | 3.14 |
| API server | `uvicorn`, **1 worker** (models a 1-vCPU Cloud Run instance) |
| Topology | load generator and server on the **same host** (shares CPU) |

The synchronous `/route` handler runs in FastAPI's thread pool. Routing is
**CPU-bound** (no I/O on the hot path when realtime is off), so a single Python
process is effectively limited by one core's worth of work plus GIL contention —
which is exactly what the concurrency sweep shows, and the motivation for
horizontal scaling in [SCALING.md](SCALING.md).

## Benchmarked city

No real-agency GTFS feed is bundled, so the "city" is a **synthetic 18×18 grid**
network (`build_grid_feed(grid=18)`) — chosen to land in the size range of a
mid-size transit system. Real-feed numbers slot into the same tables; only the
counts change.

| Metric | Value |
|---|---:|
| Stops | 324 |
| Routes | 72 |
| Trips | 2,592 |
| **Graph nodes** (events) | **34,184** |
| **Graph edges** | **77,924** |

(Reproduce: build the synthetic city and print its size —
`python -c "from transit_router.benchmark import build_grid_feed; from transit_router.graph import TimeExpandedGraph as G; print(G.build(build_grid_feed(grid=18)).graph_size())"` —
or read `graph_nodes` / `graph_edges` from `GET /health`. For a real agency feed,
`python -m transit_router graph <feed.zip>`.)

## Routing engine micro-benchmark (in-process)

`python -m transit_router bench --grid 18 --queries 400` — 400 random
origin/destination/time queries through both planners (no HTTP):

| Algorithm | p50 (ms) | p99 (ms) | p50 nodes expanded | mean nodes expanded |
|---|---:|---:|---:|---:|
| Dijkstra | 0.821 | 5.146 | 403 | 612.5 |
| A* | 0.184 | 2.009 | 58 | 127.1 |

- **A\* is ~4.5× faster** (p50) and expands **~4.8× fewer nodes** — the
  geographic heuristic prunes nodes far from the destination.
- **400/400 identical arrival times** — the heuristic is admissible, so A\* keeps
  Dijkstra's optimal answers.

## HTTP API load test (local)

`python infra/loadtest.py --url http://localhost:8099 --requests N --concurrency C`
— random queries discovered via `GET /stops`, realtime off. **Local** = the real
app served by `uvicorn` on the same host as the generator (no network), to
isolate engine/server speed.

### A\* — concurrency sweep

| Concurrency | Throughput (req/s) | p50 (ms) | p90 (ms) | p99 (ms) |
|---:|---:|---:|---:|---:|
| 1 | 585 | 1.51 | 2.35 | 3.69 |
| 2 | 633 | 2.73 | 4.38 | 13.26 |
| 4 | 773 | 4.78 | 7.21 | 12.82 |
| **8** | **912** | 8.38 | 12.04 | 16.07 |
| 16 | 683 | 19.18 | 39.70 | 66.41 |

### Dijkstra — concurrency sweep

| Concurrency | Throughput (req/s) | p50 (ms) | p99 (ms) |
|---:|---:|---:|---:|
| 1 | 440 | 1.65 | 7.28 |
| 4 | 598 | 5.95 | 18.53 |
| **8** | **646** | 12.11 | 24.40 |
| 16 | 627 | 23.62 | 63.03 |

### What the numbers say

- **Single-request latency is tiny:** A\* serves a route in **~1.5 ms p50 /
  ~3.7 ms p99** end-to-end through HTTP (graph held in memory, no I/O).
- **Peak throughput ≈ 912 req/s (A\*) at concurrency 8** on one worker. A\* beats
  Dijkstra at every concurrency (≈ +40% peak), consistent with the
  fewer-nodes-expanded result above.
- **There is a per-instance ceiling.** Past concurrency ≈ 8 (half the cores,
  with the load generator taking the rest), throughput *falls* and latency
  climbs — many CPU-bound threads contend on the GIL (the convoy effect). At
  concurrency 32 in an earlier run the instance thrashed to ~16 req/s with ~2 s
  latency. **Lesson: scale a CPU-bound router by adding instances/vCPUs
  (horizontal), not by piling concurrency onto one process** — see SCALING.md.
- `found%` ≈ 40%: random O/D at a random hour on a finite-service grid; many
  pairs have no remaining service that day. It does not affect timing (a
  "not found" still runs a full search).

## Deployed (Cloud Run)

Measured against a **real first deployment to GCP** — the same `create_app`,
deployed to Cloud Run in `us-central1` behind a Serverless VPC connector to
Memorystore Redis, with the realtime poller + subscriber jobs wired through
Pub/Sub and BigQuery. The load generator ran from a laptop over the public
internet. (Feed here is the small 3-stop sample, so server-side routing is
negligible — this measures the *platform round-trip*, not the engine.)

| Metric | Value |
|---|---|
| Service | Cloud Run, 1 vCPU (default), `us-central1` |
| Graph | 9 nodes, 12 edges, 3 stops |
| Run | 400 requests @ concurrency 16, A\*, realtime off |
| **Throughput** | **~60 req/s** |
| **p50 latency** | **261 ms** |
| **p90 / p99** | **268 ms / 337 ms** |

### What the deployed numbers say

- **Latency is network-dominated.** ~261 ms p50 is overwhelmingly client→region
  RTT plus Cloud Run request handling and the per-request BigQuery logging task —
  not routing. The same engine answers in **~1.5 ms in-process** (above); the
  ~260 ms gap is the internet and the platform, exactly as expected for a
  cross-country call to a single region.
- **Throughput here is RTT/client-bound, not a server ceiling.** ≈ concurrency ÷
  RTT (16 ÷ 0.26 s ≈ 60). Cloud Run autoscales horizontally, so real throughput
  scales with instance count and with clients closer to the region; this figure
  is the single-client, single-region floor.
- **End-to-end correctness confirmed live:** the same deployment served
  `/route` returning **08:30 scheduled → 08:40 with a live delay** sourced from
  the feed via Pub/Sub → Redis, with both `delay_snapshots` and `route_queries`
  rows landing in BigQuery.
- First-deploy issues resolved along the way (all infrastructure, none in app
  logic): un-enabled GCP APIs, a `.gcloudignore` excluding the bundled feed from
  the build context, the Memorystore VPC-peering not exporting routes to the
  connector subnet, and PowerShell comma-splitting mangling `--set-env-vars`.

## Reproduce

```bash
# 1. Serve the real API locally over a synthetic city (1 worker, no GCP needed):
PYTHONPATH=src:infra LOADTEST_GRID=18 \
  uvicorn loadtest_app:app --host 127.0.0.1 --port 8099 --workers 1

# 2. Load test it (peak-throughput point):
python infra/loadtest.py --url http://localhost:8099 --requests 1500 --concurrency 8

# 3. Engine micro-benchmark (no HTTP):
python -m transit_router bench --grid 18 --queries 400
```

## Service-date validation

The router is **service-date aware**: a query takes a date, and only trips whose
`service_id` runs that day (per `calendar.txt` ranges/weekdays + `calendar_dates.txt`
exceptions) are routable. The figures above were re-measured after adding this
filter and are unchanged (c1 p50 1.49 ms; c8 ≈ 870–917 req/s) — the per-edge
active-trip check is negligible and the per-date active set is cached.

Correctness is proven by [`tests/test_calendar.py`](tests/test_calendar.py):
a weekday-only trip is excluded on a weekend query and a weekend-only trip is
excluded on a weekday query, calendar_dates exceptions override the weekly
pattern, and an after-midnight ("owl") trip is attributed to the service day it
started on.

> **Cross-check against Google Maps.** The brief asks to re-run the validation
> O/D set against Google Maps transit directions for the correct day of week.
> That requires the Google Maps/Directions API (a key + network egress), which
> **isn't available in this environment**, so it has not been executed here. The
> procedure to run it: for each (origin, destination, date, time) in the
> validation set, call this API and the Directions API with
> `mode=transit&departure_time=<epoch for that date>`, and compare arrival times
> (expect equality up to feed/version differences and walking-transfer modeling).
> The synthetic feeds used here have no Google Maps counterpart; this check is
> meaningful only against a real agency feed that Google also ingests.

### Against deployed Cloud Run

```bash
URL=$(gcloud run services describe transit-router-api --region "$REGION" \
      --format='value(status.url)')
python infra/loadtest.py --url "$URL" --requests 5000 --concurrency 50
```

Expect higher absolute latency (network RTT + occasional cold starts) but
**throughput that scales with instance count** — Cloud Run autoscaling spreads
the CPU-bound work across instances, sidestepping the single-process ceiling
seen above.
