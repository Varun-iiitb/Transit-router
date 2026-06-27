# Scaling to 100× the data

This document is concrete about what changes when the feed grows ~100× — from
the benchmarked **324 stops / 2,592 trips / 34k nodes / 78k edges** to roughly
**~30k stops / ~260k trips / millions of stop-time events**, i.e. a large
multi-agency metro. It covers the four levers that matter, with the trade-offs of
each, plus the supporting data-store changes.

## What actually breaks at 100×

The current design (one in-memory time-expanded graph + Dijkstra/A\*, delays in
Redis, all on stateless Cloud Run) degrades along three axes:

1. **Memory.** The time-expanded graph has ~one node per stop-time *event*. 100×
   the trips ⇒ ~**3–4M nodes and ~8M edges**. As Python objects (`NamedTuple`
   nodes, per-node adjacency lists) that is multiple GB per instance — and every
   Cloud Run instance holds a full copy.
2. **Build/startup time.** We parse GTFS and build the graph at boot. At 100× that
   is tens of seconds to minutes — brutal for autoscaling cold starts.
3. **Per-query work.** Dijkstra/A\* settle every node with `time(n)+h(n) ≤
   arrival`. Denser timetables mean far more events inside that window, so each
   query settles more nodes and the ~0.2–0.8 ms search grows. Throughput per
   core (peak ≈ 900 req/s today) drops accordingly.

The four levers below attack different axes; in practice you combine them.

---

## 1. Graph partitioning by region

**What:** Split the network geographically into regions (metros, or a graph cut
via METIS/KaHIP) and build one subgraph per region. Cross-region trips route
within each region and stitch at a small set of **border/transfer nodes**, or via
a coarse **overlay graph** of inter-region connections. Shard the API and the
Redis delay state by region too.

**What changes in this system:** `TimeExpandedGraph.build` runs per region (in
parallel); the API routes a request to the owning shard(s); `DelayStore` /
Redis keys are namespaced by region; the poller can publish per-region snapshots.

**Trade-offs**
- ➕ Each subgraph fits in memory and builds fast; regions deploy and update
  independently; intra-region searches are over a much smaller graph.
- ➖ **Cross-region routing is the hard part** — you must compute and merge
  optimal paths across the cut (overlay graph or boundary stitching), which is
  fiddly to keep optimal. Requests need a router → shard mapping. Long-distance
  queries fan out to several shards. More moving parts operationally.

**Reach for it when** a single graph no longer fits an instance's RAM or takes
too long to build, and the network is geographically separable (it usually is —
most trips are local).

---

## 2. A faster router: Contraction Hierarchies or RAPTOR instead of Dijkstra

Dijkstra/A\* explore too much of a dense graph. Two established replacements:

**RAPTOR / CSA (recommended for transit).** RAPTOR works directly on the
*timetable* (routes × stops) in rounds, where round *k* = journeys with *k*
transfers — so it is **naturally multi-criteria** (arrival time *and* transfers)
and needs **no graph and no heavy preprocessing**. CSA (Connection Scan
Algorithm) scans a time-sorted array of connections once — extremely
cache-friendly. Both ingest realtime by **adjusting connection/stop times
directly**, which fits our `DelayStore` model with no rebuild.

**Contraction Hierarchies / CRP (fastest queries).** Preprocess shortcuts so
queries touch a tiny slice of the graph (µs-scale). Classic CH assumes *static*
weights; transit is time-dependent and **delays change the weights**, so you need
Time-Dependent CH or **Customizable Route Planning (CRP)** — which deliberately
separates slow topology preprocessing from a fast **customization** phase that
re-applies current weights (designed for exactly this: traffic/delay updates).

**Trade-offs**
- RAPTOR/CSA: ➕ little/no preprocessing, realtime-friendly, multi-criteria,
  simpler to keep correct under delays; eliminates the time-expanded node
  explosion entirely. ➖ A different engine to write and test; CSA must rebuild
  its sorted connection array when the schedule changes; goal-directed pruning is
  less natural than A\*.
- CH/CRP: ➕ unbeatable query latency when queries vastly outnumber updates.
  ➖ heavy preprocessing; **realtime delays force re-customization**, adding
  complexity and a pipeline; overkill unless you need sub-millisecond at huge
  scale.

**Recommendation:** move to **RAPTOR or CSA** — it is the standard answer for
realtime transit routing and aligns with how we already apply delays. Keep A\* as
the reference/oracle in tests (it already cross-checks Dijkstra for optimality).

---

## 3. Caching frequent origin–destination pairs

**What:** Most traffic is a small set of popular (origin, destination, ~departure
time) tuples. Cache computed journeys in Redis and serve hits without routing.

**What changes in this system:** add a cache check at the top of `/route`. Key =
`(origin, destination, departure_bucket, realtime_version)`; on miss, route and
store with a short TTL. Warm popular pairs proactively.

**Trade-offs**
- ➕ Cache hits drop to a ~1 ms Redis read; big throughput win for the head of
  the distribution; cheap to add.
- ➖ **Freshness vs. realtime is the catch.** Delays change every ~30 s, so a
  realtime result is only valid until the next snapshot — either a very short TTL
  or a `realtime_version` in the key (bumped per snapshot), which **collapses the
  hit rate for realtime queries**. Departure time is continuous, so you must
  bucket it (trading exactness). Only helps repeated pairs.
- Sweet spot: **scheduled** (non-realtime) queries cache extremely well and
  rarely change; cache those aggressively, and cache realtime results only within
  a snapshot window.

**Reach for it** once you can see a skewed OD distribution in the
`route_queries` BigQuery table — let the data pick what to cache/warm.

---

## 4. Horizontal scaling of Cloud Run

**What:** Routing is **stateless** given the (read-only) graph + Redis, so run
many instances behind Cloud Run's autoscaler; each holds the graph and answers
independently.

**What changes in this system:** mostly configuration. Because the work is
CPU-bound (the benchmark shows throughput *peaking* near core count and
collapsing past it), set **container concurrency low (≈ vCPUs per instance,
often 1–2)** and let Cloud Run add instances rather than oversubscribing one
process. Set `min-instances` to avoid cold starts, `max-instances` as a cost
ceiling, and size CPU/memory to fit the graph.

**Trade-offs**
- ➕ Near-linear throughput scaling, trivial operationally, no algorithm change —
  the **first lever to pull**.
- ➖ Every instance holds the **whole graph**, so at 100× the graph may not fit an
  instance's memory — which forces lever 1 (partitioning) or a compact
  representation. **Startup cost** (graph build) makes cold starts painful, so you
  pay for warm `min-instances`, or fix startup (below). Cost scales with
  instances. All instances lean on **shared Redis**, which becomes a hot
  dependency to scale/HA.

**Reach for it first**, until per-instance memory or build time forces the others.

---

## Supporting changes (the parts that quietly break first)

- **Startup / graph artifact.** Stop rebuilding from GTFS at boot. Build once,
  serialize a compact binary (pickle / FlatBuffers / `mmap`-able arrays) to GCS,
  and have instances **load** it in seconds. This fixes cold starts and makes
  autoscaling viable.
- **Compact in-memory representation.** Replace per-node Python objects/lists with
  **struct-of-arrays** (e.g. CSR adjacency in `numpy`/typed arrays). Easily ~10×
  less memory and more cache-friendly — buys a lot of headroom before lever 1.
- **Redis read pattern.** Today the API does one `HGETALL` of *all* delays per
  query — fine at 34k events, not at millions. Switch to **loading delays once
  per instance and refreshing from the Pub/Sub push** (keep the `DelayStore`
  in-process, updated by the subscription), or shard delays by region and load
  only the relevant slice. Use Redis Cluster for capacity/HA.
- **Pub/Sub message size.** A full snapshot of millions of delays can exceed the
  10 MB message limit — publish **per-region snapshots or diffs** instead of one
  global blob; the existing fan-out still applies.
- **BigQuery.** Snapshots every 30 s × millions of rows grow fast. The schema is
  already **partitioned by day and clustered** by trip/stop, so queries prune;
  add partition **expiration**, and build **rollup/materialized views** for
  dashboards instead of scanning raw snapshots.

## Suggested order of attack

1. **Horizontal Cloud Run** + fix **startup artifact** and **Redis read pattern**
   — cheap, no algorithm change, buys the most time.
2. **Compact representation** — delays the memory wall.
3. **RAPTOR/CSA** — the real fix for per-query cost and realtime at scale.
4. **Partitioning by region** — when one graph still won't fit or build in time.
5. **OD caching** — layer on top, driven by observed query skew.
