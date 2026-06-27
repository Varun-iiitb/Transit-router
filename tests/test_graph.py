"""Tests for the time-expanded graph construction."""

import pytest

from transit_router.gtfs import load_feed
from transit_router.graph import (
    TRANSFER,
    TRIP,
    WAIT,
    GraphConfig,
    TimeExpandedGraph,
    haversine_m,
)

from sample_feed import make_sample_feed_zip, make_transfer_feed_zip


@pytest.fixture
def graph(tmp_path) -> TimeExpandedGraph:
    feed = load_feed(make_sample_feed_zip(tmp_path))
    return TimeExpandedGraph.build(feed)


@pytest.fixture
def transfer_graph(tmp_path) -> TimeExpandedGraph:
    feed = load_feed(make_transfer_feed_zip(tmp_path))
    return TimeExpandedGraph.build(feed)


# --------------------------------------------------------------------- nodes
def test_node_count_merges_simultaneous_events(graph):
    # 9 distinct (stop_id, time) events across the three trips.
    assert len(graph.nodes) == 9
    # Spot-check a couple of expected nodes exist.
    assert graph.node_index("S1", 8 * 3600) is not None  # 08:00:00
    assert graph.node_index("S1", 25 * 3600 + 30 * 60) is not None  # owl 25:30:00


def test_after_midnight_node_is_present_and_ordered(graph):
    owl = graph.node_index("S1", 25 * 3600 + 30 * 60)
    assert owl is not None
    assert graph.nodes[owl].time > 86400  # past midnight, not wrapped


# --------------------------------------------------------------------- edges
def test_edge_kind_counts(graph):
    counts = graph.edges_by_kind()
    # Trip: T1 contributes 3 (dwell + 2 rides), T2 contributes 1, T3 contributes 2.
    assert counts[TRIP] == 6
    # Waiting: 3 stops x 3 events each = 2 consecutive pairs per stop.
    assert counts[WAIT] == 6
    # No two of the (far-apart) sample stops are within 200 m, and same-stop
    # transfers are off by default.
    assert counts[TRANSFER] == 0
    assert graph.edge_count() == sum(counts.values())


def test_trip_edge_weights_are_travel_time(graph):
    # T1: S1 dep 08:00 -> S2 arr 08:15 is 15 minutes of travel.
    s1 = graph.node_index("S1", 8 * 3600)
    s2_arr = graph.node_index("S2", 8 * 3600 + 15 * 60)
    trip_edges = {e.to: e for e in graph.neighbors(s1) if e.kind == TRIP}
    assert s2_arr in trip_edges
    assert trip_edges[s2_arr].weight == 15 * 60


def test_waiting_edges_chain_in_time_order(graph):
    # At S1 the three events are 08:00, 12:00, 25:30(+1d); waiting connects each
    # to the next-later one.
    s1_morning = graph.node_index("S1", 8 * 3600)
    s1_noon = graph.node_index("S1", 12 * 3600)
    wait_edges = {e.to: e for e in graph.neighbors(s1_morning) if e.kind == WAIT}
    assert s1_noon in wait_edges
    assert wait_edges[s1_noon].weight == (12 - 8) * 3600


def test_owl_trip_edge_crosses_midnight(graph):
    # T3: S2 dep 24:10 -> S1 arr 25:30 is 1h20m, computed without wrapping at 24h.
    s2 = graph.node_index("S2", 24 * 3600 + 10 * 60)
    s1 = graph.node_index("S1", 25 * 3600 + 30 * 60)
    trip_edges = {e.to: e for e in graph.neighbors(s2) if e.kind == TRIP}
    assert trip_edges[s1].weight == (25 * 3600 + 30 * 60) - (24 * 3600 + 10 * 60)


# ---------------------------------------------------- the central invariant
def test_every_edge_weight_equals_time_delta(graph):
    # This is THE property that makes shortest-path = earliest-arrival.
    for src, edge in graph.edges():
        assert edge.weight == graph.nodes[edge.to].time - graph.nodes[src].time
        assert edge.weight >= 0


def test_invariant_holds_on_transfer_feed(transfer_graph):
    for src, edge in transfer_graph.edges():
        assert edge.weight == transfer_graph.nodes[edge.to].time - transfer_graph.nodes[src].time
        assert edge.weight >= 0


# ------------------------------------------------------------------ transfers
def test_walking_transfer_edge_is_built(transfer_graph):
    counts = transfer_graph.edges_by_kind()
    assert counts[TRANSFER] == 1

    a_arrival = transfer_graph.node_index("A", 8 * 3600)  # 08:00:00
    b_departure = transfer_graph.node_index("B", 8 * 3600 + 5 * 60)  # 08:05:00
    transfers = [e for e in transfer_graph.neighbors(a_arrival) if e.kind == TRANSFER]
    assert len(transfers) == 1
    assert transfers[0].to == b_departure
    # Weight = elapsed time from arrival to the boarded departure (= 5 minutes).
    assert transfers[0].weight == 5 * 60


def test_no_transfer_to_far_stops(transfer_graph):
    # The arrival at D (08:30) has no neighbor within 200 m -> no transfer edge.
    d_arrival = transfer_graph.node_index("D", 8 * 3600 + 30 * 60)
    assert [e for e in transfer_graph.neighbors(d_arrival) if e.kind == TRANSFER] == []


def test_same_stop_transfers_are_opt_in(tmp_path):
    feed = load_feed(make_sample_feed_zip(tmp_path))
    off = TimeExpandedGraph.build(feed).edges_by_kind()[TRANSFER]
    on = TimeExpandedGraph.build(
        feed, GraphConfig(include_same_stop_transfers=True)
    ).edges_by_kind()[TRANSFER]
    assert off == 0
    assert on > 0


# ------------------------------------------------------------------- haversine
def test_haversine_known_distance():
    # 0.001 deg of latitude is ~111 m anywhere on Earth.
    d = haversine_m(40.0, -74.0, 40.001, -74.0)
    assert d == pytest.approx(111.0, abs=2.0)

    # Same point -> zero distance.
    assert haversine_m(40.0, -74.0, 40.0, -74.0) == pytest.approx(0.0, abs=1e-6)


# ----------------------------------------------------------------- size report
def test_graph_size_report(graph):
    size = graph.graph_size()
    assert size["nodes"] == 9
    assert size["edges"] == graph.edge_count()
    assert size["edges_by_kind"][TRIP] == 6
    assert isinstance(size["memory_bytes"], int)
    assert size["memory_bytes"] > 0
    assert isinstance(size["memory_human"], str)
