"""In-memory fakes for the GCP backends, so tests need no real services."""

from __future__ import annotations


class _FakePipeline:
    def __init__(self, redis: "FakeRedis") -> None:
        self._redis = redis
        self._ops: list[tuple] = []

    def delete(self, key):
        self._ops.append(("delete", key))
        return self

    def hset(self, key, mapping=None):
        self._ops.append(("hset", key, mapping or {}))
        return self

    def rename(self, src, dst):
        self._ops.append(("rename", src, dst))
        return self

    def expire(self, key, ttl):
        self._ops.append(("expire", key, ttl))
        return self

    def execute(self):
        for op in self._ops:
            self._redis._apply(op)
        self._ops = []


class FakeRedis:
    """A tiny subset of the redis-py API: hashes, pipeline, hgetall, ping.

    Values are stored as bytes, like real redis, to catch decode bugs.
    """

    def __init__(self) -> None:
        self.store: dict[str, dict[str, bytes]] = {}
        self.expires: dict[str, int] = {}

    def pipeline(self) -> _FakePipeline:
        return _FakePipeline(self)

    def _apply(self, op) -> None:
        kind = op[0]
        if kind == "delete":
            self.store.pop(op[1], None)
            self.expires.pop(op[1], None)
        elif kind == "hset":
            _, key, mapping = op
            h = self.store.setdefault(key, {})
            for field, value in mapping.items():
                h[field] = str(value).encode("utf-8")
        elif kind == "rename":
            _, src, dst = op
            self.store[dst] = self.store.pop(src, {})
        elif kind == "expire":
            _, key, ttl = op
            self.expires[key] = ttl

    def hgetall(self, key) -> dict[bytes, bytes]:
        h = self.store.get(key, {})
        return {f.encode("utf-8"): v for f, v in h.items()}

    def ping(self) -> bool:
        return True


class FakeDelayProvider:
    """Returns a fixed DelayStore; counts how often it's asked."""

    def __init__(self, store) -> None:
        self.store = store
        self.loads = 0

    def load(self):
        self.loads += 1
        return self.store

    def ping(self) -> bool:
        return True
