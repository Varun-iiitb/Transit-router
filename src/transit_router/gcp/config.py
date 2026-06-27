"""Environment-driven configuration for the GCP components.

All secrets and the feed URL come from environment variables (12-factor style),
so nothing sensitive is baked into the image. On Cloud Run these are set via
``--set-env-vars`` / ``--set-secrets`` (the latter sourced from Secret Manager).
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(slots=True)
class Settings:
    """Runtime configuration assembled from environment variables."""

    # Identity
    project_id: str

    # Feeds
    realtime_url: str  # GTFS-Realtime TripUpdates URL (the polled feed)
    static_feed: str  # path/URL to the static GTFS zip (for the graph + delay propagation)

    # Pub/Sub
    pubsub_topic: str
    pubsub_subscription: str

    # Memorystore (Redis) — hot delay state
    redis_host: str
    redis_port: int
    redis_delays_key: str
    redis_ttl_seconds: int

    # BigQuery — cold history
    bq_dataset: str
    bq_snapshots_table: str
    bq_queries_table: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            project_id=_env("GCP_PROJECT", _env("GOOGLE_CLOUD_PROJECT")),
            realtime_url=_env("GTFS_RT_URL"),
            static_feed=_env("GTFS_STATIC_FEED", "data/feed.zip"),
            pubsub_topic=_env("PUBSUB_TOPIC", "gtfs-delays"),
            pubsub_subscription=_env("PUBSUB_SUBSCRIPTION", "gtfs-delays-to-redis"),
            redis_host=_env("REDIS_HOST", "127.0.0.1"),
            redis_port=int(_env("REDIS_PORT", "6379")),
            redis_delays_key=_env("REDIS_DELAYS_KEY", "gtfs:delays"),
            redis_ttl_seconds=int(_env("REDIS_TTL_SECONDS", "120")),
            bq_dataset=_env("BQ_DATASET", "transit"),
            bq_snapshots_table=_env("BQ_SNAPSHOTS_TABLE", "delay_snapshots"),
            bq_queries_table=_env("BQ_QUERIES_TABLE", "route_queries"),
        )
