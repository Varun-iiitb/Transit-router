# transit-router

A transit routing engine built on **GTFS static** feeds.

It implements a transit routing system end to end:

1. a **loader** that parses a GTFS static feed (a zip of CSV files) into typed,
   in-memory structures,
2. a **time-expanded graph** built from that feed, on which a standard
   shortest-path algorithm computes time-dependent journeys,
3. **earliest-arrival routing** via Dijkstra *and* A\* (geographic heuristic),
   reconstructing the full itinerary,
4. a **benchmark** harness comparing the two planners,
5. **GTFS-Realtime** delay integration: routing that reflects live delays, and
6. a **Google Cloud** deployment: FastAPI on Cloud Run, Pub/Sub, Memorystore
   (Redis) and BigQuery (see [Cloud architecture](#cloud-architecture)), and
7. a **map frontend** (Leaflet, no framework) to click stops and see journeys
   (see [Frontend](#frontend)).

A CLI exposes the core (`load`, `graph`, `route`, `bench`, `poll`); a FastAPI
service exposes `POST /route`, `GET /health`, `GET /stops`, and serves the map
page at `/`.

## What is GTFS?

[GTFS static](https://gtfs.org/schedule/reference/) (General Transit Feed
Specification) is how transit agencies publish their schedules. A feed is a zip
of CSV files (`.txt` extension), each a relational table joined by string IDs:

```
routes  --(route_id)-->  trips  --(trip_id)-->  stop_times  --(stop_id)-->  stops
                           |
                           +--(service_id)-->  calendar
```

- **stops.txt** — physical places (id, name, latitude, longitude).
- **routes.txt** — rider-facing lines (e.g. "the N train").
- **trips.txt** — a single run of a vehicle along a route on a given service.
- **stop_times.txt** — every stop visited by every trip, with arrival/departure
  times and an ordering (`stop_sequence`).
- **calendar.txt** — which `service_id`s run on which days of the week (+ a
  start/end date range).
- **calendar_dates.txt** — per-date exceptions that add or remove a `service_id`
  on specific dates (e.g. holidays), overriding `calendar.txt`.

### Why `stop_times` is the table that matters most

`stop_times` is the only table that ties together **which** stop, on **which**
trip, at **what** time, in **what** order. Everything a journey planner needs to
build edges in a time-expanded graph lives here. It is also by far the largest
table — one row per stop visited by every trip — so it dominates both load time
and the eventual graph size. The other tables are essentially lookup metadata
hung off of it.

### The `24:00:00+` quirk

GTFS times are measured from midnight of the *service day*, and the hour field
**may exceed 24** to represent trips that run past midnight while still belonging
to the previous service day. For example a "Night Owl" trip might depart at
`25:30:00` — 1:30 AM the next calendar day.

If you naively parse these as wall-clock times they either crash or wrap around
to `01:30`, which silently corrupts ordering and any time arithmetic. We avoid
this by storing **integer seconds since midnight**:

| GTFS value  | seconds | meaning                          |
|-------------|--------:|----------------------------------|
| `08:30:00`  |  30,600 | 8:30 AM                          |
| `24:00:00`  |  86,400 | midnight, next calendar day      |
| `25:30:00`  |  91,800 | 1:30 AM, next calendar day       |

Because we never wrap at 24h, stop times stay monotonic across midnight and
`24:30:00` is correctly distinct from `00:30:00`.

## The time-expanded graph

Routing on a timetable is *time-dependent*: the cost of "ride from A to B"
depends on **when** you arrive at A, because you can only board vehicles that
have not yet left. A naive graph of `stop -> stop` edges cannot express this — an
edge weight would have to be a function of arrival time, which an off-the-shelf
shortest-path algorithm (Dijkstra, BFS, A\*) cannot consume.

The **time-expanded** graph removes time-dependence from the *algorithm* by
baking it into the *structure*.

### Nodes are events, not places

Each node is a single time-stamped event — a `(stop_id, time)` pair, where
`time` is seconds-since-midnight (so owl-service events keep times `>= 86400` and
stay correctly ordered; see the loader notes on the `24:00:00+` quirk).
Simultaneous events at the same stop collapse into one node to keep the graph
compact.

### Three kinds of edges

| Edge       | From → To                                   | Weight                       |
|------------|---------------------------------------------|------------------------------|
| `trip`     | consecutive events on the same trip         | travel time (and dwell time) |
| `wait`     | each event → the next-later event at a stop | wait time                    |
| `transfer` | an arrival → earliest boardable departure at a stop within ~200 m (haversine) | walk + residual wait |

Transfer edges connect only to the *earliest* feasible departure at each nearby
stop; the destination stop's `wait` chain reaches every later departure from
there, so one edge per (arrival, neighbor stop) covers all journeys without
blowing up the edge count. Same-stop boarding is already modeled losslessly by
`wait` edges (wait in place, then take a departure's `trip` edge), so same-stop
transfer edges are off by default.

### Why a plain shortest-path algorithm now handles time

Here is the whole trick, stated as an invariant the code maintains:

> For **every** edge `u → v`, `weight == time(v) − time(u)`, and every weight
> is `≥ 0`.

Three consequences follow, and together they *are* the design:

1. **Path length = elapsed wall-clock time.** Because each edge's weight is the
   time gap it spans, the total weight of any path telescopes to
   `time(last) − time(first)`. A path's cost is literally how long the journey
   takes.

2. **Shortest path = earliest arrival.** Minimizing total weight from a chosen
   departure node to any node at the destination stop minimizes arrival time.
   That is exactly the journey-planning question — answered by an *unmodified*
   shortest-path search.

3. **Time-dependence lives in the edges, not the code.** "You can't board a bus
   that already left" is enforced structurally: a `transfer`/`wait` edge to an
   earlier event simply does not exist, and `trip` edges only ever point forward
   in time. The algorithm never reasons about clocks — it just relaxes edges. All
   weights being non-negative is also what lets Dijkstra apply directly.

This is the core design decision of the project. The price is a larger graph
(one node per event rather than per stop), which is why the representation and
its memory footprint matter — see below.

### Representation and size

The graph is stored as **adjacency lists** (`list[list[Edge]]`), not an
adjacency matrix: with `E ≪ V²` for transit networks, lists cost `O(V + E)`
memory instead of `O(V²)`, and iterating a node's out-edges is what shortest-path
search actually needs. `stop_id` strings are interned so the many events at one
stop share a single string object.

`TimeExpandedGraph.graph_size()` reports the node count, edge count (broken down
by kind) and an approximate in-memory footprint:

```python
from transit_router.gtfs import load_feed
from transit_router.graph import TimeExpandedGraph

graph = TimeExpandedGraph.build(load_feed("data/my_city.zip"))
print(graph.graph_size())
# {'nodes': ..., 'edges': ..., 'edges_by_kind': {...}, 'memory_bytes': ..., 'memory_human': '...'}
```

## Service-date awareness

Routing is tied to a **service date** so journeys can never chain trips that
don't run on the same day (e.g. mixing a weekday and a weekend trip — an
impossible route). [`Feed.active_service_ids(date)`](src/transit_router/models.py)
returns the services running on a calendar date by applying `calendar.txt`
(weekday flags within the start/end range) and then overlaying
`calendar_dates.txt` exceptions; `Feed.active_trip_ids(date)` narrows that to
trip ids.

The router takes that active-trip set and **only boards trips in it** — wait and
transfer edges are always allowed (they board nothing), so the filter is both
necessary and sufficient to keep impossible trips out of any journey.

**After-midnight is handled correctly.** A trip with a stop time past `24:00:00`
belongs to the *service day it started on*, not the calendar day the clock rolled
into. Because every event lives on one seconds-since-midnight axis and edges only
move forward in time, a journey departing late on day *D* can use day-*D* trips
that run past midnight (times ≥ 86400), but cannot reach day *D+1*'s morning trips
(their times are small numbers, i.e. "in the past" on that axis) — exactly the
required behavior.

## Earliest-arrival routing

Given an origin stop, a destination stop and a departure time, [`router.py`](src/transit_router/router.py)
finds the earliest possible arrival and the full itinerary. The algorithm is a
textbook **Dijkstra with a binary heap** (`heapq`) — nothing about it knows that
the graph encodes time. That knowledge lives entirely in the edges (see above).

### Mapping the request to a start node

A traveler "at the origin at time *t*" is placed at the **earliest event node at
that stop with time ≥ *t*** (binary search over the stop's time-sorted events).
From there the stop's `wait` chain reaches every later event, so this single
node is a sufficient source. If no event exists at or after *t*, there is no
journey.

### Why we can stop as soon as a destination node settles

Dijkstra settles nodes in non-decreasing distance order, and with non-negative
weights a node's distance is **final the moment it is popped** from the heap.
Here distance equals arrival time, so the first popped node belonging to the
destination stop has the smallest arrival time of *any* destination node — no
node settled later can have an earlier time. We therefore return immediately,
without exploring the rest of the graph. (All weights are non-negative because
every edge points forward in time, which is exactly what licenses Dijkstra in
the first place.)

### Reconstructing the itinerary

During the search we store a parent pointer for each settled node:
`node -> (previous_node, edge_used)`. From the settled destination node we walk
these pointers back to the source and reverse, yielding the edge-by-edge path.
That path is then collapsed into rider-facing **legs**:

- consecutive `trip` edges with the same `trip_id` → one **ride**,
- consecutive `wait` edges → one **wait**,
- each `transfer` edge → one **transfer (walk)**.

```python
from transit_router.router import earliest_arrival, format_journey

journey = earliest_arrival(graph, "S1", "S3", 8 * 3600)  # depart 08:00:00
print(journey.arrival_time)          # 30600  (08:30:00)
print(format_journey(journey, feed)) # human-readable itinerary
```

## A\* with a geographic heuristic

Dijkstra explores outward from the origin in all directions — on this graph it
settles *every* reachable event whose time is earlier than the answer. A\* adds a
heuristic `h(n)` that estimates the remaining time to the destination and orders
the heap by `f(n) = g(n) + h(n)`, so the search is pulled toward the goal.

The search code is shared: A\* is the same routine as Dijkstra with a non-zero
heuristic (`h ≡ 0` *is* Dijkstra). The heuristic is:

```
h(n) = haversine(n.stop, destination) / max_vehicle_speed
```

where `max_vehicle_speed` is the fastest speed observed on any trip segment in
the feed (straight-line distance between consecutive stops ÷ scheduled time).

### Why it's admissible (never overestimates)

A heuristic is *admissible* if it never exceeds the true remaining cost; that is
what guarantees A\* still returns the optimal (earliest) arrival. Here the true
remaining time from `n` to the destination satisfies:

```
actual_remaining
  = (real path distance) / (real speeds) + (any waiting)
  ≥ (straight-line distance) / max_vehicle_speed      # path ≥ straight line; speed ≤ max; waiting ≥ 0
  = h(n)
```

Each inequality is one physical fact: you can't travel less than the straight-line
distance, you can't go faster than the fastest vehicle in the feed, and waiting
only adds time. So `h(n) ≤ actual_remaining` always — the heuristic is admissible,
and A\* returns the **same arrival time as Dijkstra**.

It is in fact also *consistent* (`h(u) ≤ weight(u,v) + h(v)` for every edge, which
follows from the triangle inequality on distances plus `weight(u,v) ≥
dist(u,v)/max_speed`), so A\* never re-expands a settled node.

### Measured speedup

`bench` runs random origin/destination/time queries through both planners. On a
synthetic 18×18 grid network (~34k nodes, ~78k edges, 400 queries):

```
  Algorithm    p50 (ms)   p99 (ms)   p50 exp.    mean exp.
  ---------- ---------- ---------- ---------- ------------
  Dijkstra        0.821      5.146        403        612.5
  A*              0.184      2.009         58        127.1

  Latency speedup (p50):   4.47x
  Node-expansion speedup:  4.82x
  Arrival times identical: 400/400 (optimality preserved)
```

**Why A\* expands far fewer nodes:** Dijkstra settles a node as soon as its
arrival time is reached, so it expands *every* reachable node with
`time(n) ≤ answer` — a disk growing in all directions. A\* only expands a node
when `time(n) + h(n) ≤ answer`, i.e. when even the optimistic straight-line
completion still beats the best answer. Nodes geographically far from the
destination carry a large `h` and are pruned, so the search becomes a narrow
beam toward the goal instead of a disk. The advantage grows with network size
(more nodes to prune), and the arrival times stay identical because the
heuristic is admissible.

## GTFS-Realtime delays

A GTFS-Realtime **TripUpdates** feed is a Protocol Buffer (parsed with
[`gtfs-realtime-bindings`](https://pypi.org/project/gtfs-realtime-bindings/))
that reports, per trip, how far ahead/behind schedule each stop is. The
[`poll`](src/transit_router/realtime.py) flow fetches it from a URL (or local
file), parses it, and loads per-(trip, stop) delays in seconds into a
**`DelayStore`**. (GTFS-RT delays *propagate*: an update at one stop applies to
every following stop on the trip until the next update — the parser replays each
trip's stop sequence and carries delays forward.)

### Design choice: a delay store, not a rebuilt graph

The static time-expanded graph is **never rebuilt** when delays arrive. Instead
the `DelayStore` is consulted at search time, and a delay shifts an edge's
*effective* weight on the fly:

```
effective_time(event) = scheduled_time(event) + delay(trip, stop)
```

Why separate them? The graph topology (hundreds of thousands of nodes/edges) is
*slow-changing* — it only changes when the published schedule changes. Live
delays are *fast-changing* — a new snapshot every ~30 seconds. Rebuilding the
whole graph each poll would re-parse every trip and re-wire every edge just to
nudge some timestamps. Keeping delays in a small mutable dictionary makes a poll
an **O(updates) dictionary swap**, while routing reads the dictionary. Slow-
changing structure and fast-changing state stay cleanly decoupled.

### How a delay mutates effective edge weights

The search becomes time-dependent: instead of a fixed weight, each edge computes
the actual arrival time at its head given your clock time at its tail (see
`_effective_arrival` in [`router.py`](src/transit_router/router.py)):

- **trip** edges look up `delay(trip, stop)` — unambiguous because trip edges
  carry their `trip_id`, even though nodes are shared across trips. The vehicle
  departs at `scheduled + delay`; you must be there by then (else you've missed
  it), and you arrive downstream at that stop's `scheduled + delay`.
- **wait** edges carry lateness forward: you reach the next event at
  `max(now, scheduled)` — waiting absorbs small delays, propagates large ones.
- **transfer** edges add the fixed walking time, then the destination stop's
  wait chain (and the next trip edge's feasibility check) decides whether the
  connection still holds.

Every edge function is monotonic in your arrival time (FIFO), which is what keeps
Dijkstra/A\* correct. With an empty `DelayStore` it reduces *exactly* to the
scheduled search. The A\* heuristic stays admissible because delays only ever
*add* time, so a schedule-based lower bound is still a lower bound.

### Routing reflects the delay — example

A rider goes `X →(trip P)→ Alpha`, walks ~111 m to Bravo, and catches a Q trip
to the destination. When trip P runs 10 minutes late it misses the 08:05
connection, and the router automatically re-plans onto the 08:20 trip:

```
=== SCHEDULED ===                    === WITH LIVE DELAYS ===
  07:00 Board P at Origin             07:00 Board P at Origin
  08:00 Alight at Alpha               08:10 Alight at Alpha       (P +10 min)
  08:00 Transfer to Bravo             08:10 Transfer to Bravo
  08:05 Board Q1 at Bravo             08:11 Wait at Bravo until 08:20
  08:30 Alight at Dest                08:20 Board Q2 at Bravo      (missed Q1!)
                                      08:45 Alight at Dest
Earliest arrival: 08:30           Earliest arrival: 08:45  (+15 min)
```

## Cloud architecture

The system runs on Google Cloud as four decoupled pieces. Full diagram,
deployment commands and rationale are in [`infra/`](infra/README.md).

- **Routing API** — FastAPI ([`api.py`](src/transit_router/api.py)) on **Cloud
  Run**, graph built in memory at startup. `POST /route`, `GET /health`. Reads
  current delays from Redis once per query; logs each query to BigQuery via a
  background task.
- **Realtime poller** — a **Cloud Run job** triggered by **Cloud Scheduler**
  (~30s) that polls the GTFS-Realtime feed, parses + propagates delays, and
  publishes a snapshot to **Pub/Sub** ([`gcp/poller.py`](src/transit_router/gcp/poller.py)).
- **Delay-state writer** — a **Cloud Run** subscriber that consumes Pub/Sub and
  fans each snapshot out to **Memorystore (Redis)** and **BigQuery**
  ([`gcp/subscriber.py`](src/transit_router/gcp/subscriber.py)).
- **Analytics** — every delay snapshot and every routing query land in
  **BigQuery** for historical analysis ([`gcp/bigquery_sink.py`](src/transit_router/gcp/bigquery_sink.py)).

The router itself is unchanged: the API loads a full delay snapshot from Redis in
one `HGETALL` into an in-memory `DelayStore`, then routes — so per-query work is
one round trip, not one-per-edge.

### Why each component (the part interviewers drill into)

- **Pub/Sub decouples the poller from the router.** The poller just fetches and
  publishes; it never knows who consumes. Consumers scale and fail
  independently, Pub/Sub buffers and redelivers if one is down, and fan-out lets
  Redis and BigQuery each be a subscription — adding a consumer is config, not
  code.
- **Redis holds the *hot* state, not BigQuery.** Routing needs current delays in
  ~1 ms on every request; an in-memory `HGETALL` delivers that. Redis overwrites
  in place (it *is* a snapshot) and a TTL makes delays expire if the poller dies
  — failing safe to the schedule. BigQuery on the request path would be
  hundreds of ms and billed per scan.
- **BigQuery holds the *cold* history, not Redis.** Analytics scans millions of
  rows over weeks (columnar, MPP, SQL) — impossible to keep in Redis RAM and
  with no query engine there anyway. The two stores split by access pattern: hot
  point reads vs. cold scans, both analytics writes off the request path.

Containers: [`Dockerfile.api`](Dockerfile.api) (service) and
[`Dockerfile.worker`](Dockerfile.worker) (poller job + subscriber service, one
image, command overridden per deploy). All config — including the feed URL and
secrets — is environment variables ([`infra/env.example`](infra/env.example)).

```bash
# Run the API locally (graph from a static feed; no Redis/BQ required):
GTFS_STATIC_FEED=data/feed.zip \
  uvicorn transit_router.api:create_production_app --factory --port 8080
curl -s localhost:8080/health
curl -s localhost:8080/route -H 'content-type: application/json' \
  -d '{"origin":"S1","destination":"S3","date":"2024-06-07","departure_time":"08:00","use_realtime":false}'
```

## Frontend

A single, framework-free page ([`web/index.html`](src/transit_router/web/index.html))
using **Leaflet** from a CDN, served by the API at `/`. It:

1. fetches `GET /stops` and plots every stop as a circle marker,
2. lets you **click two stops** to set origin (green) and destination (red),
3. takes a departure time, algorithm, and a "use live delays" toggle,
4. calls `POST /route` and draws the journey as a polyline — **blue** for rides,
   **dashed orange** for walking transfers — with each leg labelled,
5. shows the **arrival time** and total duration, an ordered itinerary, and a
   **live-delay indicator**: a yellow `● live · N trip(s) delayed` badge when
   realtime data changed the result, green `● live · on schedule` when realtime
   was applied but nothing was late, or grey `scheduled` when delays were off.

It is same-origin with the API (so `fetch('/route')` needs no CORS), but the API
also sets permissive CORS so the page works if opened standalone during dev.

```bash
# Serve the API + map locally against a static feed:
GTFS_STATIC_FEED=data/feed.zip \
  uvicorn transit_router.api:create_production_app --factory --port 8080
# then open http://localhost:8080/
```

## Benchmarks & scaling

- [BENCHMARKS.md](BENCHMARKS.md) — measured throughput and p50/p99 latency for
  the routing engine and the HTTP API, plus the benchmarked city's graph size.
  Headline: on an 18×18 grid (**34,184 nodes / 77,924 edges**), A\* serves a
  route in **~1.5 ms p50** and the single API worker peaks at **~912 req/s**.
  Load test harness: [`infra/loadtest.py`](infra/loadtest.py) (point `--url` at a
  local instance or the deployed Cloud Run URL).
- [SCALING.md](SCALING.md) — what concretely changes at 100× the data: region
  **partitioning**, replacing Dijkstra with **RAPTOR/CSA or contraction
  hierarchies**, **caching** frequent O-D pairs, and **horizontal** Cloud Run
  scaling — with the trade-offs of each.

## Project layout

```
transit-router/
├── src/transit_router/
│   ├── __init__.py
│   ├── __main__.py        # `python -m transit_router`
│   ├── models.py          # typed dataclasses: Stop, Route, Trip, StopTime, Calendar, Feed
│   ├── gtfs.py            # the feed loader + GTFS time parsing
│   ├── graph.py           # the time-expanded graph + haversine + size reporting
│   ├── router.py          # Dijkstra + A* routing, heuristic, itinerary legs
│   ├── benchmark.py       # synthetic grid feed + Dijkstra-vs-A* benchmark harness
│   ├── realtime.py        # GTFS-Realtime TripUpdates parsing + DelayStore
│   ├── api.py             # FastAPI service (/route, /health, /stops, / map page)
│   ├── cli.py             # argparse CLI (load, graph, route, bench, poll)
│   ├── web/index.html     # Leaflet map frontend (single page, no framework)
│   └── gcp/               # Cloud glue: config, snapshot, pubsub, redis, bigquery,
│       └── ...            #            poller (job), subscriber (service)
├── tests/                 # pytest suite + in-memory sample feeds & fakes
├── infra/                 # GCP architecture, deploy.sh, BigQuery schema, env.example,
│   └── loadtest.py        #   load-test harness + loadtest_app.py local instance
├── Dockerfile.api         # routing API image
├── Dockerfile.worker      # poller job + subscriber service image
├── data/                  # drop GTFS zips here (git-ignored)
├── BENCHMARKS.md          # measured throughput / latency + graph size
├── SCALING.md             # what changes at 100x the data, with tradeoffs
├── requirements.txt
├── pyproject.toml
└── README.md
```

## Setup

```bash
cd transit-router
python -m venv .venv
# Windows:        .venv\Scripts\activate
# macOS / Linux:  source .venv/bin/activate
pip install -r requirements.txt
```

The core engine (loader, graph, router, benchmark, realtime parsing) needs only
the standard library plus `gtfs-realtime-bindings`. The API needs `fastapi`; the
cloud components additionally need `redis` and `google-cloud-*` (the `gcp`
extra). For development/tests: `pip install -e ".[dev,gcp]"`.

## Usage

```bash
# Run via the module (no install required) ...
python -m transit_router load data/my_city.zip

# ... or, after `pip install -e .`, via the console script:
transit-router load data/my_city.zip
```

Example output:

```
Loaded GTFS feed: data/my_city.zip
  Stops:                  3,512
  Routes:                   120
  Trips:                 18,940
  Stop-time events:     412,003
  Services:                   6
```

Build the time-expanded graph and report its size:

```bash
python -m transit_router graph data/my_city.zip --transfer-radius 200
```

```
Built time-expanded graph from: data/my_city.zip
  Nodes:                 612,004
  Edges:               1,488,221
    trip:                 399,063
    wait:                 612,000
    transfer:             477,158  (<= 200 m)
  Memory (approx.):        118.7 MiB
```

Plan a journey (`route <origin> <dest> <time> <feed> --date <YYYY-MM-DD>`; time is
`HH:MM` or `HH:MM:SS`, hours may exceed 24). The **date is required** — only trips
running that service day are used (see [Service-date awareness](#service-date-awareness)):

```bash
python -m transit_router route S1 S3 08:00 data/my_city.zip --date 2024-06-07
```

```
Itinerary: Downtown -> Uptown
  Requested departure: 08:00:00
  Earliest arrival:    08:30:00
  Total time:          30 min

  08:00:00  Board trip T1 (1 Main Line) at Downtown
  08:30:00  Alight at Uptown (30 min ride)
```

Add `--astar` to route with the geographic heuristic instead of Dijkstra (same
itinerary, fewer nodes explored):

```bash
python -m transit_router route S1 S3 08:00 data/my_city.zip --date 2024-06-07 --astar
```

The command exits `0` on success, `1` on input/feed errors, and `2` when no
journey exists.

Benchmark Dijkstra vs A\* (uses a self-contained synthetic grid by default; pass
`--feed PATH` to benchmark a real GTFS zip):

```bash
python -m transit_router bench --grid 18 --queries 400
# or:  python -m transit_router bench --feed data/my_city.zip --queries 500
```

Poll a GTFS-Realtime TripUpdates feed once and report how many trips are delayed
(`--feed` lets delays propagate along each trip's stops):

```bash
python -m transit_router poll https://example.com/realtime/TripUpdates.pb --feed data/my_city.zip
```

Route with live delays — prints the scheduled itinerary, the delayed one, and
the arrival shift (the realtime source may be an http(s) URL or a local `.pb`):

```bash
python -m transit_router route X Y 07:00 data/my_city.zip --date 2024-06-07 --realtime data/TripUpdates.pb
```

## Testing

```bash
pip install pytest      # or: pip install -e ".[dev]"
pytest
```

The suite builds tiny GTFS feeds in memory — including a deliberate
after-midnight trip, and a second feed with two stops ~111 m apart to exercise
walking transfers. It asserts the loader parses counts, coordinates, route/trip
joins, blank (non-timepoint) times, calendar day flags, and `24:00:00+` handling;
and that the graph builds the right trip/wait/transfer edges, preserves the
`weight == time(to) − time(from)` invariant on every edge, and reports its size.
Router tests cover direct rides, missing-the-bus, the after-midnight owl trip,
walking-transfer reconstruction, no-route cases, and a brute-force cross-check
that Dijkstra's answer really is the earliest reachable arrival. A\* tests assert
it returns identical arrival times to Dijkstra (sample, transfer and grid feeds),
that the heuristic is zero at the destination and never overestimates the true
remaining time, and that A\* expands no more nodes than Dijkstra. Realtime tests
cover the `DelayStore`, protobuf parse + delay propagation along a trip, a delay
shifting an arrival time, an empty store matching the scheduled result, and a
delay causing a missed connection that re-plans onto a later trip (under both
Dijkstra and A\*). Cloud tests (using in-memory fakes for Redis/Pub/Sub/BigQuery)
cover the FastAPI `/route` and `/health` endpoints — scheduled and delay-aware
routing, graceful degradation when Redis is down, analytics recording — plus
snapshot serialization, the Redis write/load round trip, the poller publishing a
propagated snapshot, and the subscriber fanning out to Redis + BigQuery. Frontend
endpoints are covered too: `GET /stops` returns coordinate-bearing stops, and `/`
serves the Leaflet page. Service-date tests
([`test_calendar.py`](tests/test_calendar.py)) prove `active_service_ids` applies
weekday/range rules and `calendar_dates` exceptions, and that **a weekday-only
trip is excluded on a weekend query and a weekend-only trip on a weekday query**.

## Roadmap

- [x] GTFS static feed loader → typed in-memory structures
- [x] `load` CLI command with summary stats
- [x] Time-expanded routing graph from `stop_times` (trip / wait / transfer edges)
- [x] `graph` CLI command with node/edge counts and memory footprint
- [x] Earliest-arrival routing (Dijkstra) with itinerary reconstruction + `route` CLI
- [x] A\* with an admissible geographic heuristic + Dijkstra-vs-A\* `bench` harness
- [x] GTFS-Realtime TripUpdates: `DelayStore` + delay-aware routing + `poll` CLI
- [x] FastAPI service (`POST /route`, `GET /health`) + Cloud Run / Pub/Sub / Redis / BigQuery
- [x] Leaflet map frontend (`GET /stops`, served at `/`) with live-delay indicator
- [ ] Draw real route geometry from `shapes.txt` (currently straight leg segments)
- [x] Service-date awareness: `calendar` + `calendar_dates` filtering (date-aware routing)
- [ ] Multi-criteria search (arrival time *and* number of transfers, Pareto)
- [ ] Spatial index for transfer candidates (replace the O(stops²) scan)
- [ ] Terraform for the GCP infra (replace the imperative `deploy.sh`)
