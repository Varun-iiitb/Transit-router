"""Tests for the A* router: equivalence with Dijkstra, admissibility, speedup."""

import pytest

from transit_router.benchmark import build_grid_feed, run_benchmark
from transit_router.graph import TimeExpandedGraph
from transit_router.gtfs import load_feed
from transit_router.router import (
    GeoHeuristic,
    compute_max_speed,
    earliest_arrival,
    earliest_arrival_astar,
    plan,
)

from sample_feed import make_sample_feed_zip, make_transfer_feed_zip


def H(h, m=0, s=0):
    return h * 3600 + m * 60 + s


@pytest.fixture
def sample(tmp_path):
    feed = load_feed(make_sample_feed_zip(tmp_path))
    return feed, TimeExpandedGraph.build(feed)


@pytest.fixture
def transfer(tmp_path):
    feed = load_feed(make_transfer_feed_zip(tmp_path))
    return feed, TimeExpandedGraph.build(feed)


@pytest.fixture(scope="module")
def grid():
    feed = build_grid_feed(grid=6)
    return feed, TimeExpandedGraph.build(feed)


# --------------------------------------------------- equivalence with Dijkstra
@pytest.mark.parametrize(
    "origin,dest,dep",
    [
        ("S1", "S3", H(8)),
        ("S1", "S3", H(8, 1)),
        ("S1", "S2", H(8)),
        ("S3", "S1", H(23, 50)),
        ("S3", "S1", H(12)),
        ("S1", "S3", H(26)),  # no route
    ],
)
def test_astar_matches_dijkstra_sample(sample, origin, dest, dep):
    feed, graph = sample
    dij = earliest_arrival(graph, origin, dest, dep)
    ast = earliest_arrival_astar(graph, feed, origin, dest, dep)
    if dij is None:
        assert ast is None
    else:
        assert ast is not None
        assert ast.arrival_time == dij.arrival_time


def test_astar_matches_dijkstra_transfer(transfer):
    feed, graph = transfer
    dij = earliest_arrival(graph, "C", "D", H(7))
    ast = earliest_arrival_astar(graph, feed, "C", "D", H(7))
    assert ast.arrival_time == dij.arrival_time == H(8, 30)
    assert [leg.kind for leg in ast.legs] == [leg.kind for leg in dij.legs]


def test_astar_matches_dijkstra_on_grid(grid):
    feed, graph = grid
    stops = list(graph.stop_nodes)
    # A spread of corner-to-corner and mid queries.
    for origin, dest in [
        ("s_0_0", "s_5_5"),
        ("s_5_0", "s_0_5"),
        ("s_0_0", "s_3_3"),
        ("s_2_4", "s_4_1"),
    ]:
        assert origin in stops and dest in stops
        dij = earliest_arrival(graph, origin, dest, H(7))
        ast = earliest_arrival_astar(graph, feed, origin, dest, H(7))
        assert dij is not None and ast is not None
        assert dij.arrival_time == ast.arrival_time


# ----------------------------------------------------------------- heuristic
def test_max_speed_is_positive(sample):
    feed, graph = sample
    assert compute_max_speed(graph, feed) > 0


def test_heuristic_is_zero_at_destination(grid):
    feed, graph = grid
    max_speed = compute_max_speed(graph, feed)
    h = GeoHeuristic(graph, feed, "s_3_3", max_speed)
    dest_node = graph.stop_nodes["s_3_3"][0]
    assert h(dest_node) == pytest.approx(0.0)


def test_heuristic_never_overestimates(grid):
    """Admissibility: h(stop) <= the true optimal remaining time to the dest.

    For each origin stop we compute the real earliest arrival with Dijkstra and
    check the heuristic's lower bound does not exceed the actual remaining time.
    """
    feed, graph = grid
    destination = "s_5_5"
    max_speed = compute_max_speed(graph, feed)
    h = GeoHeuristic(graph, feed, destination, max_speed)

    for origin in graph.stop_nodes:
        if origin == destination:
            continue
        result = plan(graph, origin, destination, H(7))
        if result.journey is None:
            continue  # unreachable: nothing to bound
        source = graph.earliest_node_at_or_after(origin, H(7))
        actual_remaining = result.journey.arrival_time - graph.nodes[source].time
        # The heuristic depends only on the stop, so evaluate it at the source node.
        assert h(source) <= actual_remaining + 1e-6


# ------------------------------------------------------------- speedup / stats
def test_astar_expands_no_more_than_dijkstra(grid):
    feed, graph = grid
    max_speed = compute_max_speed(graph, feed)
    for origin, dest in [("s_0_0", "s_5_5"), ("s_5_0", "s_0_5"), ("s_2_2", "s_4_4")]:
        dij = plan(graph, origin, dest, H(7))
        ast = plan(graph, origin, dest, H(7), GeoHeuristic(graph, feed, dest, max_speed))
        assert ast.nodes_expanded <= dij.nodes_expanded


def test_benchmark_runs_and_is_consistent():
    result = run_benchmark(build_grid_feed(grid=6), n_queries=40, seed=7)
    # Optimality preserved on every query.
    assert result.identical == result.n_queries
    # A* should not expand more nodes on average than Dijkstra.
    assert result.astar["mean_expanded"] <= result.dijkstra["mean_expanded"]
    assert result.routable > 0
