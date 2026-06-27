"""Tests for the FastAPI routing service using injected fakes."""

import pytest
from fastapi.testclient import TestClient

from transit_router.api import create_app
from transit_router.gcp.bigquery_sink import NullQuerySink
from transit_router.graph import TimeExpandedGraph
from transit_router.gtfs import load_feed
from transit_router.realtime import DelayStore

from fakes import FakeDelayProvider
from sample_feed import make_sample_feed_zip


def H(h, m=0, s=0):
    return h * 3600 + m * 60 + s


@pytest.fixture
def feed(tmp_path):
    return load_feed(make_sample_feed_zip(tmp_path))


@pytest.fixture
def graph(feed):
    return TimeExpandedGraph.build(feed)


FRI = "2024-06-07"  # a Friday  -> WEEKDAY services (T1, T2) run
SAT = "2024-06-08"  # a Saturday -> WEEKEND service (T3) runs


def _client(graph, feed, provider=None, sink=None):
    app = create_app(graph, feed, delay_provider=provider, query_sink=sink, clock=lambda: 1_700_000_000)
    return TestClient(app)


# ------------------------------------------------------------------- health
def test_health(graph, feed):
    client = _client(graph, feed)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["graph_nodes"] == 9
    assert body["realtime_available"] is False  # no provider wired


def test_health_realtime_available(graph, feed):
    client = _client(graph, feed, provider=FakeDelayProvider(DelayStore()))
    assert client.get("/health").json()["realtime_available"] is True


# ------------------------------------------------------------- frontend/stops
def test_stops_endpoint(graph, feed):
    client = _client(graph, feed)
    body = client.get("/stops").json()
    assert body["count"] == 3  # sample feed has three coordinate-bearing stops
    ids = {s["id"] for s in body["stops"]}
    assert ids == {"S1", "S2", "S3"}
    downtown = next(s for s in body["stops"] if s["id"] == "S1")
    assert downtown["name"] == "Downtown"
    assert downtown["lat"] == pytest.approx(40.7128)


def test_index_page_served(graph, feed):
    client = _client(graph, feed)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "leaflet" in resp.text.lower()
    assert "/route" in resp.text and "/stops" in resp.text


# -------------------------------------------------------------------- route
def test_route_scheduled(graph, feed):
    sink = NullQuerySink()
    client = _client(graph, feed, sink=sink)
    resp = client.post(
        "/route",
        json={"origin": "S1", "destination": "S3", "date": FRI, "departure_time": "08:00",
              "algorithm": "dijkstra", "use_realtime": False},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["found"] is True
    assert body["service_date"] == FRI
    assert body["arrival_time"] == "08:30:00"
    assert body["arrival_seconds"] == H(8, 30)
    assert body["used_realtime"] is False
    assert len(body["legs"]) == 1
    assert body["legs"][0]["trip_id"] == "T1"
    assert body["legs"][0]["from_stop_name"] == "Downtown"
    # Query was recorded to the analytics sink (via background task).
    assert len(sink.records) == 1
    assert sink.records[0]["origin"] == "S1"


def test_route_astar_matches(graph, feed):
    client = _client(graph, feed)
    resp = client.post(
        "/route",
        json={"origin": "S1", "destination": "S3", "date": FRI, "departure_time": "08:00",
              "algorithm": "astar", "use_realtime": False},
    )
    assert resp.json()["arrival_seconds"] == H(8, 30)


def test_route_with_realtime_delay(graph, feed):
    # Whole T1 trip 10 minutes late, supplied via the (fake) Redis provider.
    store = DelayStore()
    for stop in ("S1", "S2", "S3"):
        store.set("T1", stop, 600)
    provider = FakeDelayProvider(store)
    client = _client(graph, feed, provider=provider)

    resp = client.post(
        "/route",
        json={"origin": "S1", "destination": "S3", "date": FRI, "departure_time": "08:00",
              "use_realtime": True},
    )
    body = resp.json()
    assert body["found"] is True
    assert body["arrival_time"] == "08:40:00"  # shifted by the delay
    assert body["used_realtime"] is True
    assert body["delayed_trips"] == 1
    assert provider.loads == 1  # delays read exactly once per query


def test_route_no_journey(graph, feed):
    client = _client(graph, feed)
    resp = client.post(
        "/route",
        json={"origin": "S1", "destination": "S3", "date": FRI, "departure_time": "26:00",
              "use_realtime": False},
    )
    assert resp.status_code == 200
    assert resp.json()["found"] is False


def test_route_weekday_trip_excluded_on_weekend(graph, feed):
    # T1 (S1->S3) is a WEEKDAY trip; on a Saturday it must not be usable.
    client = _client(graph, feed)
    fri = client.post("/route", json={"origin": "S1", "destination": "S3",
                                       "date": FRI, "departure_time": "08:00",
                                       "use_realtime": False}).json()
    sat = client.post("/route", json={"origin": "S1", "destination": "S3",
                                       "date": SAT, "departure_time": "08:00",
                                       "use_realtime": False}).json()
    assert fri["found"] is True            # weekday: T1 runs
    assert sat["found"] is False           # weekend: T1 excluded, no journey


def test_missing_date_is_rejected(graph, feed):
    client = _client(graph, feed)
    resp = client.post(
        "/route",
        json={"origin": "S1", "destination": "S3", "departure_time": "08:00"},
    )
    assert resp.status_code == 422  # date is required


def test_bad_date_is_rejected(graph, feed):
    client = _client(graph, feed)
    resp = client.post(
        "/route",
        json={"origin": "S1", "destination": "S3", "date": "not-a-date",
              "departure_time": "08:00"},
    )
    assert resp.status_code == 400


def test_route_unknown_stop(graph, feed):
    client = _client(graph, feed)
    resp = client.post(
        "/route",
        json={"origin": "NOPE", "destination": "S3", "date": FRI, "departure_time": "08:00"},
    )
    assert resp.status_code == 404


def test_route_bad_time(graph, feed):
    client = _client(graph, feed)
    resp = client.post(
        "/route",
        json={"origin": "S1", "destination": "S3", "date": FRI, "departure_time": "not-a-time"},
    )
    assert resp.status_code == 400


def test_route_degrades_when_redis_fails(graph, feed):
    class BrokenProvider:
        def load(self):
            raise RuntimeError("redis down")

        def ping(self):
            return False

    client = _client(graph, feed, provider=BrokenProvider())
    resp = client.post(
        "/route",
        json={"origin": "S1", "destination": "S3", "date": FRI, "departure_time": "08:00",
              "use_realtime": True},
    )
    body = resp.json()
    # Falls back to the schedule instead of failing the request.
    assert body["found"] is True
    assert body["arrival_time"] == "08:30:00"
    assert body["used_realtime"] is False
