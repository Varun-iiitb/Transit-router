# transit-router on Google Cloud

This folder documents how the system runs on GCP and how to deploy it.

## Architecture

```
                         Cloud Scheduler (every 30s)
                                   │ triggers
                                   ▼
                        ┌─────────────────────┐     fetch + parse
                        │  Poller (Run JOB)    │◀───── GTFS-Realtime TripUpdates
                        │  gcp/poller.py       │        (URL in env / Secret Mgr)
                        └──────────┬───────────┘
                                   │ publish snapshot (JSON)
                                   ▼
                         ┌───────────────────┐
                         │   Pub/Sub topic   │   gtfs-delays
                         └─────────┬─────────┘
                                   │ fan-out (≥1 subscription)
                                   ▼
                        ┌──────────────────────┐
                        │ Subscriber (Run SVC) │  gcp/subscriber.py
                        │  always-on, min=1    │
                        └─────┬───────────┬────┘
                  write hot   │           │  append cold
                              ▼           ▼
                   ┌────────────────┐  ┌──────────────────┐
                   │  Memorystore   │  │     BigQuery     │
                   │  (Redis)       │  │  delay_snapshots │
                   │  current delays│  │  route_queries   │
                   └───────┬────────┘  └────────▲─────────┘
                  HGETALL  │ per query           │ background insert
                           ▼                     │
                   ┌──────────────────────────────┐
   client ───────▶│   Routing API (Cloud Run SVC) │  api.py
   POST /route    │   FastAPI, graph in memory     │
   GET  /health   └──────────────────────────────┘
```

Everything talks to Memorystore over a **Serverless VPC Access connector**
(Memorystore has a private IP; Cloud Run is serverless).

## The three "why this component" answers

These are the design decisions worth being able to defend.

### 1. Why Pub/Sub between the poller and everything else?

**To decouple producing delays from consuming them.** The poller's only job is
to fetch and parse the feed; it should not know who needs the result, how many
consumers exist, or whether they're healthy.

- **Independent lifecycles & scaling.** The poller is a 30s batch job. The Redis
  writer is always-on. BigQuery loading is bursty. Each fails and scales on its
  own. If the Redis writer is down for a minute, Pub/Sub **buffers and redelivers**
  — the poller never blocks or errors because a consumer is slow.
- **Fan-out.** One published snapshot reaches *every* subscription. Hot state
  (Redis) and cold history (BigQuery) are naturally two subscriptions on the same
  topic. Adding a third consumer (alerting, a second region) is a new
  subscription — **zero change to the poller**.
- **At-least-once delivery.** Acks + redelivery mean a crashed consumer doesn't
  drop data. The poller emitting and the router reading are never coupled in time.

Without Pub/Sub the poller would have to write Redis *and* BigQuery itself,
knowing both of their addresses and retry semantics — turning a trivial job into
a fragile orchestrator.

### 2. Why Redis (Memorystore) for the hot delay state — not BigQuery?

**Because routing needs the current delays in ~1 ms, on every request.**

- Redis is in-memory: one `HGETALL` returns the whole current delay set in
  single-digit milliseconds, and the router then consults it thousands of times
  during a search with no further network calls.
- We only ever need the **latest** value per (trip, stop). Redis overwrites in
  place — it *is* a snapshot. No history to wade through.
- **Staleness is built in.** Each snapshot sets a TTL. If the poller dies, the
  delays expire and routing falls back to the schedule — failing *safe* instead
  of serving hours-old "live" data.

BigQuery on the request path would add hundreds of ms to seconds per query and
bill per byte scanned — wrong tool for a hot point-read.

### 3. Why BigQuery for the cold historical data — not Redis?

**Because analytics is a scan-everything, write-once workload.**

- Questions like "which routes are chronically late at 8am?" or "p99 latency
  last month?" scan **millions of rows over weeks**. BigQuery is columnar, MPP,
  SQL — built for exactly that. Tables are partitioned by day and clustered so
  those scans stay cheap.
- This data is append-only and read rarely. Keeping a month of 30-second
  snapshots in Redis RAM would be absurdly expensive, and Redis has no analytical
  query engine anyway.

So the two stores split cleanly by **access pattern**: Redis = tiny / current /
microsecond point reads (hot); BigQuery = huge / historical / second-scale scans
(cold). Both analytics writes happen **off the request path** (subscriber +
FastAPI background task), so logging never slows a route response.

## Components → code

| Component            | Cloud product          | Code                              |
|----------------------|------------------------|-----------------------------------|
| Routing API          | Cloud Run service      | `src/transit_router/api.py`       |
| Realtime poller      | Cloud Run job + Scheduler | `src/transit_router/gcp/poller.py` |
| Snapshot transport   | Pub/Sub topic + subs   | `src/transit_router/gcp/pubsub.py` |
| Delay-state writer   | Cloud Run service      | `src/transit_router/gcp/subscriber.py` + `redis_store.py` |
| Hot delay state      | Memorystore (Redis)    | `src/transit_router/gcp/redis_store.py` |
| Analytics            | BigQuery               | `src/transit_router/gcp/bigquery_sink.py` |

## Endpoints

```
POST /route   {origin, destination, departure_time, algorithm?, use_realtime?}
              -> {found, arrival_time, total_seconds, legs[], used_realtime, latency_ms, ...}
GET  /health  -> {status, version, graph_nodes, graph_edges, realtime_available}
```

## Deploy

1. Fill in `infra/env.example`.
2. Build the static graph feed and bundle it into the images (`COPY data/feed.zip`
   in the Dockerfiles) or mount it; point `GTFS_STATIC_FEED` at it.
3. Run `infra/deploy.sh` (read it first — it enables APIs, builds images, and
   creates Pub/Sub, Memorystore, the VPC connector, BigQuery, the Run service/
   job, and the Scheduler trigger).
4. Create the BigQuery tables with `infra/bigquery/schema.sql`.

### The 30-second cadence caveat

Cloud Scheduler cron granularity is 1 minute. To poll every 30s, the robust
options are: (a) run the poller as a small **always-on loop** (`while: poll;
sleep 30`) on Cloud Run with min-instances=1 instead of a Scheduler-triggered
job, or (b) schedule two jobs a minute apart with a 30s offset. `deploy.sh` shows
the job+Scheduler wiring; pick the cadence approach that fits your SLA.

## Secrets & config

All configuration is environment variables (see `env.example`). The realtime
feed URL — which often embeds an API key — is stored in **Secret Manager** and
injected with `--set-secrets`, never baked into an image or committed.
