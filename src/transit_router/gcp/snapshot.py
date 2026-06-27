"""The delay-snapshot message that flows poller -> Pub/Sub -> {Redis, BigQuery}.

A snapshot is the *full* set of current per-(trip, stop) delays at one instant.
Publishing whole snapshots (rather than incremental diffs) keeps every consumer
stateless: a consumer that just started, or that missed a message, recovers
completely from the next snapshot. The payload is compact JSON so it is trivial
to inspect, replay, and load into BigQuery.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from transit_router.realtime import DelayStore


@dataclass(slots=True)
class DelaySnapshot:
    feed_url: str
    snapshot_epoch: int  # seconds since the Unix epoch when the feed was polled
    delays: list[tuple[str, str, int]]  # (trip_id, stop_id, delay_seconds)

    def to_dict(self) -> dict:
        return {
            "feed_url": self.feed_url,
            "snapshot_epoch": self.snapshot_epoch,
            "delays": [[t, s, d] for (t, s, d) in self.delays],
        }

    def to_json_bytes(self) -> bytes:
        return json.dumps(self.to_dict(), separators=(",", ":")).encode("utf-8")

    @classmethod
    def from_dict(cls, data: dict) -> "DelaySnapshot":
        return cls(
            feed_url=data.get("feed_url", ""),
            snapshot_epoch=int(data.get("snapshot_epoch", 0)),
            delays=[(t, s, int(d)) for (t, s, d) in data.get("delays", [])],
        )

    @classmethod
    def from_json_bytes(cls, data: bytes) -> "DelaySnapshot":
        return cls.from_dict(json.loads(data.decode("utf-8")))

    def to_delay_store(self) -> DelayStore:
        store = DelayStore()
        for trip_id, stop_id, delay in self.delays:
            store.set(trip_id, stop_id, delay)
        return store

    def delayed_trip_count(self) -> int:
        return len({t for (t, _s, d) in self.delays if d != 0})
