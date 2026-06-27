"""HTTP load test for the routing API.

Fires a batch of random origin/destination/time queries at the ``/route``
endpoint with a fixed concurrency, then reports throughput and latency
percentiles. Point it at a locally-served instance or at the deployed Cloud Run
URL:

    python infra/loadtest.py --url http://localhost:8099 --requests 2000 --concurrency 32
    python infra/loadtest.py --url https://transit-router-api-xxxx.run.app --requests 5000

It discovers stops via ``GET /stops`` so it works against any feed.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor

import httpx


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, round(pct / 100.0 * len(s)) - 1))
    return s[k]


def build_queries(stop_ids, n, seed, algorithm, realtime, date):
    rng = random.Random(seed)
    queries = []
    for _ in range(n):
        origin = rng.choice(stop_ids)
        destination = rng.choice(stop_ids)
        while destination == origin:
            destination = rng.choice(stop_ids)
        hour = rng.randint(6, 20)
        queries.append(
            {
                "origin": origin,
                "destination": destination,
                "date": date,
                "departure_time": f"{hour:02d}:00",
                "algorithm": algorithm,
                "use_realtime": realtime,
            }
        )
    return queries


def run(url: str, n: int, concurrency: int, seed: int, algorithm: str, realtime: bool,
        date: str) -> dict:
    client = httpx.Client(base_url=url, timeout=30.0)
    health = client.get("/health").json()
    stop_ids = [s["id"] for s in client.get("/stops").json()["stops"]]
    if len(stop_ids) < 2:
        raise SystemExit("feed has fewer than 2 stops with coordinates")

    queries = build_queries(stop_ids, n, seed, algorithm, realtime, date)
    latencies: list[float] = []
    statuses: dict[int, int] = {}
    found = 0

    def one(q):
        t0 = time.perf_counter()
        r = client.post("/route", json=q)
        ms = (time.perf_counter() - t0) * 1000.0
        ok = r.status_code == 200 and r.json().get("found", False)
        return ms, r.status_code, ok

    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for ms, code, ok in pool.map(one, queries):
            latencies.append(ms)
            statuses[code] = statuses.get(code, 0) + 1
            found += int(ok)
    elapsed = time.perf_counter() - start
    client.close()

    return {
        "url": url,
        "graph_nodes": health.get("graph_nodes"),
        "graph_edges": health.get("graph_edges"),
        "stops": len(stop_ids),
        "requests": n,
        "concurrency": concurrency,
        "algorithm": algorithm,
        "use_realtime": realtime,
        "elapsed_s": round(elapsed, 3),
        "throughput_rps": round(n / elapsed, 1),
        "found_pct": round(100.0 * found / n, 1),
        "statuses": statuses,
        "p50_ms": round(percentile(latencies, 50), 2),
        "p90_ms": round(percentile(latencies, 90), 2),
        "p99_ms": round(percentile(latencies, 99), 2),
        "max_ms": round(max(latencies), 2),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default="http://localhost:8099")
    ap.add_argument("--requests", type=int, default=2000)
    ap.add_argument("--concurrency", type=int, default=32)
    ap.add_argument("--seed", type=int, default=1234)
    ap.add_argument("--algorithm", default="astar", choices=["astar", "dijkstra"])
    ap.add_argument("--realtime", action="store_true")
    ap.add_argument("--date", default="2024-06-07", help="service date (YYYY-MM-DD)")
    ap.add_argument("--json", action="store_true", help="emit raw JSON only")
    args = ap.parse_args()

    result = run(
        args.url, args.requests, args.concurrency, args.seed, args.algorithm,
        args.realtime, args.date,
    )

    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    print(f"Load test: {result['url']}")
    print(f"  Graph:       {result['graph_nodes']:,} nodes, {result['graph_edges']:,} edges, "
          f"{result['stops']:,} stops")
    print(f"  Requests:    {result['requests']:,} @ concurrency {result['concurrency']} "
          f"({result['algorithm']}, realtime={result['use_realtime']})")
    print(f"  Statuses:    {result['statuses']}  (found {result['found_pct']}%)")
    print(f"  Throughput:  {result['throughput_rps']:,} req/s  "
          f"(wall {result['elapsed_s']}s)")
    print(f"  Latency:     p50 {result['p50_ms']} ms  |  p90 {result['p90_ms']} ms  |  "
          f"p99 {result['p99_ms']} ms  |  max {result['max_ms']} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
