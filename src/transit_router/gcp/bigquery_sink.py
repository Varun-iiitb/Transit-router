"""Cold historical analytics in BigQuery.

Why BigQuery holds the cold data (and Redis does not)
-----------------------------------------------------
We want to answer questions like "which routes are chronically late at 8am?" or
"how did p99 query latency trend last month?". That means scanning millions of
rows accumulated over weeks — an *analytical*, append-only, write-once/read-rarely
workload. BigQuery is built for exactly this: cheap columnar storage, massively
parallel scans, SQL. Redis would be the wrong tool — it is memory-bound (you
can't keep a month of 30-second snapshots in RAM affordably) and has no
analytical query engine.

So the two stores are complementary, split by access pattern:

* **Redis** — tiny, current, microsecond point reads on the request path (hot).
* **BigQuery** — huge, historical, second-scale scans off the request path (cold).

Both ``delay_snapshots`` and ``route_queries`` are written off the hot path:
snapshots from the Pub/Sub subscriber, queries from a FastAPI background task —
so analytics never slows down a route response.

The row builders below are pure functions (no client), so they are unit-tested
directly. :class:`BigQuerySink` lazily imports ``google-cloud-bigquery``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional, Protocol

from transit_router.gcp.snapshot import DelaySnapshot


def _epoch_to_iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def snapshot_to_rows(snapshot: DelaySnapshot) -> list[dict]:
    """One BigQuery row per (trip, stop) delay in the snapshot."""
    ts = _epoch_to_iso(snapshot.snapshot_epoch)
    return [
        {
            "snapshot_ts": ts,
            "feed_url": snapshot.feed_url,
            "trip_id": trip_id,
            "stop_id": stop_id,
            "delay_seconds": delay,
        }
        for (trip_id, stop_id, delay) in snapshot.delays
    ]


def build_query_record(
    *,
    origin: str,
    destination: str,
    service_date: str,
    departure_seconds: int,
    algorithm: str,
    used_realtime: bool,
    found: bool,
    arrival_seconds: Optional[int],
    total_seconds: Optional[int],
    num_legs: int,
    latency_ms: float,
    query_epoch: float,
) -> dict:
    """A single ``route_queries`` row describing one routing request."""
    return {
        "query_ts": _epoch_to_iso(int(query_epoch)),
        "service_date": service_date,
        "origin": origin,
        "destination": destination,
        "departure_seconds": departure_seconds,
        "algorithm": algorithm,
        "used_realtime": used_realtime,
        "found": found,
        "arrival_seconds": arrival_seconds,
        "total_seconds": total_seconds,
        "num_legs": num_legs,
        "latency_ms": latency_ms,
    }


class QuerySink(Protocol):
    def write_query(self, record: dict) -> None: ...


class NullQuerySink:
    """No-op sink (used when analytics is disabled or in tests)."""

    def __init__(self) -> None:
        self.records: list[dict] = []

    def write_query(self, record: dict) -> None:
        self.records.append(record)


class BigQuerySink:
    """Streams snapshot rows and query rows into BigQuery tables."""

    def __init__(self, project_id: str, dataset: str, snapshots_table: str, queries_table: str):
        from google.cloud import bigquery  # lazy

        self._client = bigquery.Client(project=project_id)
        self._snapshots = f"{project_id}.{dataset}.{snapshots_table}"
        self._queries = f"{project_id}.{dataset}.{queries_table}"

    def write_snapshot(self, snapshot: DelaySnapshot) -> None:
        rows = snapshot_to_rows(snapshot)
        if rows:
            self._insert(self._snapshots, rows)

    def write_query(self, record: dict) -> None:
        self._insert(self._queries, [record])

    def _insert(self, table: str, rows: list[dict]) -> None:
        errors = self._client.insert_rows_json(table, rows)
        if errors:  # pragma: no cover - depends on live BigQuery
            raise RuntimeError(f"BigQuery insert errors for {table}: {errors}")
