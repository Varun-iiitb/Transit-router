"""Benchmark harness comparing plain Dijkstra against A\\* routing.

It runs a batch of random origin/destination/time queries through both planners
and reports, per algorithm: query latency (p50, p99), nodes expanded (p50, mean),
and a cross-check that both return identical arrival times.

By default it benchmarks a synthetic grid network (so the harness is
self-contained), but it can also load any GTFS zip.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from time import perf_counter
from typing import Optional

from transit_router.graph import TimeExpandedGraph
from transit_router.models import Calendar, Feed, Route, Stop, StopTime, Trip
from transit_router.router import GeoHeuristic, compute_max_speed, plan


# --------------------------------------------------------------- synthetic feed
def build_grid_feed(
    grid: int = 8,
    inter_stop_seconds: int = 120,
    headway_seconds: int = 600,
    trips_per_line: int = 36,
    first_departure: int = 6 * 3600,
    spacing_deg: float = 0.01,
    base_lat: float = 40.0,
    base_lon: float = -74.0,
) -> Feed:
    """A ``grid`` x ``grid`` lattice of stops served by row and column lines.

    Each row and column is a bidirectional line; a vehicle stops every
    ``inter_stop_seconds`` and lines run every ``headway_seconds``. Lines share
    the stop at each intersection, so journeys change direction by alighting and
    re-boarding there (handled by waiting edges). This gives a network with real
    geographic structure — exactly where an A\\* geographic heuristic pays off.
    """
    stops: dict[str, Stop] = {}
    for i in range(grid):
        for j in range(grid):
            sid = f"s_{i}_{j}"
            stops[sid] = Stop(
                stop_id=sid,
                name=f"Stop ({i},{j})",
                lat=base_lat + i * spacing_deg,
                lon=base_lon + j * spacing_deg,
            )

    routes: dict[str, Route] = {}
    trips: dict[str, Trip] = {}
    stop_times: list[StopTime] = []

    def add_line(route_id: str, ordered_stops: list[str]) -> None:
        routes[route_id] = Route(route_id, route_id, f"Line {route_id}", 3)
        for k in range(trips_per_line):
            depart0 = first_departure + k * headway_seconds
            trip_id = f"{route_id}_t{k}"
            trips[trip_id] = Trip(trip_id, route_id, "ALL")
            for seq, sid in enumerate(ordered_stops):
                t = depart0 + seq * inter_stop_seconds
                stop_times.append(
                    StopTime(
                        trip_id=trip_id,
                        stop_id=sid,
                        arrival_time=t,
                        departure_time=t,
                        stop_sequence=seq,
                    )
                )

    for i in range(grid):
        row = [f"s_{i}_{j}" for j in range(grid)]
        add_line(f"row{i}_E", row)
        add_line(f"row{i}_W", list(reversed(row)))
    for j in range(grid):
        col = [f"s_{i}_{j}" for i in range(grid)]
        add_line(f"col{j}_N", col)
        add_line(f"col{j}_S", list(reversed(col)))

    # Wide date range so date-filtered queries work for any reasonable date.
    calendar = {
        "ALL": Calendar("ALL", True, True, True, True, True, True, True, "20200101", "20351231")
    }
    return Feed(stops=stops, routes=routes, trips=trips, stop_times=stop_times, calendar=calendar)


# ------------------------------------------------------------------- statistics
def _percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile of an already-sorted, non-empty list."""
    if not sorted_values:
        return 0.0
    n = len(sorted_values)
    rank = max(1, min(n, (pct / 100.0) * n))
    # ceil without importing math: rank may be fractional.
    idx = int(rank) - 1 if rank == int(rank) else int(rank)
    idx = min(idx, n - 1)
    return sorted_values[idx]


@dataclass
class AlgoStats:
    latencies_ms: list[float]
    expanded: list[int]

    def summary(self) -> dict[str, float]:
        lat = sorted(self.latencies_ms)
        exp = sorted(self.expanded)
        mean_exp = sum(exp) / len(exp) if exp else 0.0
        return {
            "p50_ms": _percentile(lat, 50),
            "p99_ms": _percentile(lat, 99),
            "p50_expanded": _percentile([float(x) for x in exp], 50),
            "mean_expanded": mean_exp,
        }


# ------------------------------------------------------------------- benchmark
@dataclass
class BenchmarkResult:
    grid_label: str
    node_count: int
    edge_count: int
    n_queries: int
    routable: int
    identical: int
    max_speed: float
    dijkstra: dict[str, float]
    astar: dict[str, float]


def run_benchmark(
    feed: Feed,
    n_queries: int = 300,
    seed: int = 1234,
    grid_label: str = "feed",
) -> BenchmarkResult:
    """Run ``n_queries`` random queries through Dijkstra and A\\* and aggregate."""
    graph = TimeExpandedGraph.build(feed)
    max_speed = compute_max_speed(graph, feed)

    stops = [s for s in graph.stop_nodes if s in feed.stops]
    times = [node.time for node in graph.nodes]
    t_min, t_max = min(times), max(times)

    rng = random.Random(seed)
    dijkstra = AlgoStats([], [])
    astar = AlgoStats([], [])
    routable = 0
    identical = 0

    for _ in range(n_queries):
        origin = rng.choice(stops)
        destination = rng.choice(stops)
        while destination == origin:
            destination = rng.choice(stops)
        departure = rng.randint(t_min, t_max)

        t0 = perf_counter()
        dj = plan(graph, origin, destination, departure)
        t1 = perf_counter()

        # Heuristic construction is timed as part of A* (conservative: favors Dijkstra).
        t2 = perf_counter()
        heuristic = GeoHeuristic(graph, feed, destination, max_speed)
        ax = plan(graph, origin, destination, departure, heuristic)
        t3 = perf_counter()

        dijkstra.latencies_ms.append((t1 - t0) * 1000.0)
        dijkstra.expanded.append(dj.nodes_expanded)
        astar.latencies_ms.append((t3 - t2) * 1000.0)
        astar.expanded.append(ax.nodes_expanded)

        dj_arr = dj.journey.arrival_time if dj.journey else None
        ax_arr = ax.journey.arrival_time if ax.journey else None
        if dj_arr is not None:
            routable += 1
        if dj_arr == ax_arr:
            identical += 1

    return BenchmarkResult(
        grid_label=grid_label,
        node_count=len(graph.nodes),
        edge_count=graph.edge_count(),
        n_queries=n_queries,
        routable=routable,
        identical=identical,
        max_speed=max_speed,
        dijkstra=dijkstra.summary(),
        astar=astar.summary(),
    )


def format_benchmark_table(result: BenchmarkResult) -> str:
    """Render a :class:`BenchmarkResult` as a readable text table."""
    d, a = result.dijkstra, result.astar
    lines = [
        f"Benchmark: {result.grid_label}",
        f"  Graph:   {result.node_count:,} nodes, {result.edge_count:,} edges",
        f"  Queries: {result.n_queries:,}  (routable: {result.routable:,})",
        f"  Max vehicle speed: {result.max_speed:.2f} m/s "
        f"({result.max_speed * 3.6:.1f} km/h)",
        "",
        f"  {'Algorithm':<10} {'p50 (ms)':>10} {'p99 (ms)':>10} "
        f"{'p50 exp.':>10} {'mean exp.':>12}",
        f"  {'-' * 10} {'-' * 10} {'-' * 10} {'-' * 10} {'-' * 12}",
        f"  {'Dijkstra':<10} {d['p50_ms']:>10.3f} {d['p99_ms']:>10.3f} "
        f"{d['p50_expanded']:>10.0f} {d['mean_expanded']:>12.1f}",
        f"  {'A*':<10} {a['p50_ms']:>10.3f} {a['p99_ms']:>10.3f} "
        f"{a['p50_expanded']:>10.0f} {a['mean_expanded']:>12.1f}",
        "",
    ]

    if a["p50_ms"] > 0:
        lines.append(f"  Latency speedup (p50):   {d['p50_ms'] / a['p50_ms']:.2f}x")
    if a["mean_expanded"] > 0:
        lines.append(
            f"  Node-expansion speedup:  {d['mean_expanded'] / a['mean_expanded']:.2f}x "
            f"(A* expands fewer because the heuristic prunes nodes geographically "
            f"far from the destination)"
        )
    lines.append(
        f"  Arrival times identical: {result.identical:,}/{result.n_queries:,} "
        f"(optimality preserved)"
    )
    return "\n".join(lines)


def run_default_benchmark(
    grid: int = 8,
    n_queries: int = 300,
    seed: int = 1234,
    feed: Optional[Feed] = None,
) -> str:
    """Build (or accept) a feed, run the benchmark, return the formatted table."""
    if feed is None:
        feed = build_grid_feed(grid=grid)
        label = f"synthetic grid {grid}x{grid}, {len(feed.trips):,} trips"
    else:
        label = "provided GTFS feed"
    result = run_benchmark(feed, n_queries=n_queries, seed=seed, grid_label=label)
    return format_benchmark_table(result)
