"""Hot delay state in Memorystore (Redis).

Why Redis holds the hot state (and BigQuery does not)
-----------------------------------------------------
Routing is latency-critical and read-heavy: every query needs the *current*
delays in single-digit milliseconds. Redis is an in-memory key/value store built
exactly for that — a single ``HGETALL`` returns the whole current delay set in
~1 ms. BigQuery, by contrast, is an analytical warehouse: queries take hundreds
of milliseconds to seconds and it is billed/optimised for scans over huge
historical tables, not point reads on the request path. Putting the live lookup
in BigQuery would make every route query slow and expensive.

Two more reasons Redis fits "current state":

* **It is naturally a snapshot.** We only ever need the latest value per
  (trip, stop); Redis overwrites in place. History is BigQuery's job.
* **Staleness is built in.** Each snapshot sets a TTL on the key. If the poller
  dies, the delays simply expire and routing falls back to the schedule —
  failing safe rather than serving stale "live" data forever.

Storage model: one Redis hash (``settings.redis_delays_key``), field
``"{trip_id}\\x1f{stop_id}"`` -> delay seconds. Each snapshot replaces the hash
atomically (via a temp key + ``RENAME``) so readers never see a half-written set.
"""

from __future__ import annotations

from transit_router.gcp.snapshot import DelaySnapshot
from transit_router.realtime import DelayStore

_SEP = "\x1f"  # unit separator — safe inside trip/stop ids


def _field(trip_id: str, stop_id: str) -> str:
    return f"{trip_id}{_SEP}{stop_id}"


def _split(field: str) -> tuple[str, str]:
    trip_id, _, stop_id = field.partition(_SEP)
    return trip_id, stop_id


def write_snapshot_to_redis(client, key: str, snapshot: DelaySnapshot, ttl_seconds: int) -> None:
    """Atomically replace the delay hash with ``snapshot`` and set its TTL.

    Builds the new hash under a temp key, then ``RENAME``s it over the live key
    so concurrent readers always see a complete, consistent snapshot.
    """
    tmp_key = f"{key}:staging"
    mapping = {_field(t, s): d for (t, s, d) in snapshot.delays}

    pipe = client.pipeline()
    pipe.delete(tmp_key)
    if mapping:
        pipe.hset(tmp_key, mapping=mapping)
        pipe.rename(tmp_key, key)
        pipe.expire(key, ttl_seconds)
    else:
        # Empty snapshot: clear live state (everything back on schedule).
        pipe.delete(key)
    pipe.execute()


def load_delays_from_redis(client, key: str) -> DelayStore:
    """Read the whole current delay set into an in-memory :class:`DelayStore`.

    One ``HGETALL`` per route query — the store is then consulted thousands of
    times during the search with zero further network calls.
    """
    raw = client.hgetall(key)
    store = DelayStore()
    for field, value in raw.items():
        if isinstance(field, bytes):
            field = field.decode("utf-8")
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        trip_id, stop_id = _split(field)
        store.set(trip_id, stop_id, int(value))
    return store


class RedisDelayWriter:
    """Pub/Sub consumer sink: write each snapshot into Redis."""

    def __init__(self, client, key: str, ttl_seconds: int) -> None:
        self._client = client
        self._key = key
        self._ttl = ttl_seconds

    def write(self, snapshot: DelaySnapshot) -> None:
        write_snapshot_to_redis(self._client, self._key, snapshot, self._ttl)


class RedisDelayProvider:
    """Routing-service dependency: load current delays from Redis per query."""

    def __init__(self, client, key: str) -> None:
        self._client = client
        self._key = key

    def load(self) -> DelayStore:
        return load_delays_from_redis(self._client, self._key)

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception:
            return False


def connect_redis(host: str, port: int):
    """Create a Redis client (lazy import of the ``redis`` package)."""
    import redis  # lazy

    return redis.Redis(host=host, port=port)
