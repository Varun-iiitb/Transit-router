"""Tests for earliest-arrival routing on the sample feeds."""

import pytest

from transit_router.graph import TimeExpandedGraph
from transit_router.gtfs import load_feed
from transit_router.router import earliest_arrival, format_journey, format_seconds

from sample_feed import make_sample_feed_zip, make_transfer_feed_zip


def H(h, m=0, s=0):
    return h * 3600 + m * 60 + s


@pytest.fixture
def feed(tmp_path):
    return load_feed(make_sample_feed_zip(tmp_path))


@pytest.fixture
def graph(feed):
    return TimeExpandedGraph.build(feed)


@pytest.fixture
def transfer_feed(tmp_path):
    return load_feed(make_transfer_feed_zip(tmp_path))


@pytest.fixture
def transfer_graph(transfer_feed):
    return TimeExpandedGraph.build(transfer_feed)


# ------------------------------------------------------------- basic routing
def test_direct_ride(graph):
    # Leave S1 at 08:00 exactly -> board T1, arrive S3 at 08:30.
    journey = earliest_arrival(graph, "S1", "S3", H(8))
    assert journey is not None
    assert journey.arrival_time == H(8, 30)
    assert len(journey.legs) == 1
    leg = journey.legs[0]
    assert leg.kind == "ride"
    assert leg.trip_id == "T1"
    assert leg.from_stop == "S1" and leg.to_stop == "S3"
    assert leg.dep_time == H(8) and leg.arr_time == H(8, 30)


def test_missing_the_earlier_bus_takes_the_later_one(graph):
    # Departing one minute after T1 leaves S1, you must wait for T2 at noon.
    journey = earliest_arrival(graph, "S1", "S3", H(8, 1))
    assert journey is not None
    assert journey.arrival_time == H(12, 30)
    ride = [leg for leg in journey.legs if leg.kind == "ride"]
    assert len(ride) == 1
    assert ride[0].trip_id == "T2"


def test_intermediate_stop(graph):
    journey = earliest_arrival(graph, "S1", "S2", H(8))
    assert journey is not None
    assert journey.arrival_time == H(8, 15)  # T1 arrives S2 at 08:15
    assert journey.legs[0].trip_id == "T1"


# ------------------------------------------------------- after-midnight (owl)
def test_owl_trip_crosses_midnight(graph):
    # T3 runs S3 23:50 -> S2 24:10 -> S1 25:30. Arrival time stays past 86400.
    journey = earliest_arrival(graph, "S3", "S1", H(23, 50))
    assert journey is not None
    assert journey.arrival_time == H(25, 30)
    assert journey.arrival_time > 86400
    ride = [leg for leg in journey.legs if leg.kind == "ride"]
    assert len(ride) == 1 and ride[0].trip_id == "T3"
    # Formatting shows the 25:30:00 (not 01:30:00) convention.
    assert format_seconds(journey.arrival_time) == "25:30:00"


def test_wait_then_owl(graph):
    # Arriving at S3 at noon, the only onward service to S1 is the 23:50 owl.
    journey = earliest_arrival(graph, "S3", "S1", H(12))
    assert journey is not None
    assert journey.arrival_time == H(25, 30)
    kinds = [leg.kind for leg in journey.legs]
    assert "wait" in kinds  # wait at S3 until the owl departs
    assert "ride" in kinds


# ------------------------------------------------------------ no-route cases
def test_no_service_after_departure(graph):
    # Nothing departs S1 at or after 26:00 -> no journey.
    assert earliest_arrival(graph, "S1", "S3", H(26)) is None


def test_unknown_origin(graph):
    assert earliest_arrival(graph, "NOPE", "S3", H(8)) is None


def test_same_origin_and_destination(graph):
    journey = earliest_arrival(graph, "S1", "S1", H(8))
    assert journey is not None
    assert journey.arrival_time == H(8)
    assert journey.legs == []


# ------------------------------------------------------- transfer reconstruction
def test_journey_with_walking_transfer(transfer_graph):
    # C -(ride P)-> A -(walk)-> B -(ride Q)-> D
    journey = earliest_arrival(transfer_graph, "C", "D", H(7))
    assert journey is not None
    assert journey.arrival_time == H(8, 30)

    kinds = [leg.kind for leg in journey.legs]
    assert kinds == ["ride", "transfer", "ride"]

    first, transfer, second = journey.legs
    assert first.trip_id == "P" and first.from_stop == "C" and first.to_stop == "A"
    assert transfer.from_stop == "A" and transfer.to_stop == "B"
    assert second.trip_id == "Q" and second.from_stop == "B" and second.to_stop == "D"


# --------------------------------------------------------------- presentation
def test_format_journey_is_readable(graph, feed):
    journey = earliest_arrival(graph, "S1", "S3", H(8))
    text = format_journey(journey, feed)
    assert "Downtown" in text  # origin stop name
    assert "Uptown" in text  # destination stop name
    assert "Board trip T1" in text
    assert "08:00:00" in text and "08:30:00" in text


def test_optimality_against_brute_force(graph):
    # Cross-check earliest arrival against a direct scan of all reachable
    # destination nodes from the same source.
    origin, dest, dep = "S1", "S3", H(8)
    journey = earliest_arrival(graph, origin, dest, dep)

    # Brute force: BFS over the graph from the source, collect every reachable
    # node at the destination stop, take the minimum time.
    source = graph.earliest_node_at_or_after(origin, dep)
    seen = {source}
    stack = [source]
    best = None
    while stack:
        u = stack.pop()
        if graph.nodes[u].stop_id == dest:
            t = graph.nodes[u].time
            best = t if best is None else min(best, t)
        for edge in graph.neighbors(u):
            if edge.to not in seen:
                seen.add(edge.to)
                stack.append(edge.to)

    assert journey.arrival_time == best
