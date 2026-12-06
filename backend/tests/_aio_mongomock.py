"""tests/_aio_mongomock.py - async facade over mongomock for router tests.

Why: mongomock gives real Mongo query semantics ($or, $exists, $in, update
operators, unique indexes) without a server; the routers under test await
Motor-style calls, so every collection method is wrapped as a coroutine.
Only the methods the Aurem Deploy tests use are exposed; anything else
raises AttributeError instead of being guessed.
"""
from __future__ import annotations

import mongomock

_ASYNC_METHODS = {
    "find_one", "insert_one", "update_one", "update_many", "delete_one",
    "delete_many", "count_documents", "find_one_and_update", "create_index",
}


class _Cursor:
    def __init__(self, cur):
        self._cur = cur

    def sort(self, *a, **k):
        self._cur = self._cur.sort(*a, **k)
        return self

    def limit(self, n):
        self._cur = self._cur.limit(n)
        return self

    async def to_list(self, length=None):
        return list(self._cur)

    def __aiter__(self):
        self._it = iter(self._cur)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


class _Collection:
    def __init__(self, col):
        self._col = col

    def find(self, *a, **k):
        return _Cursor(self._col.find(*a, **k))

    def __getattr__(self, name):
        if name not in _ASYNC_METHODS:
            raise AttributeError(name)
        fn = getattr(self._col, name)

        async def _call(*a, **k):
            return fn(*a, **k)

        return _call


class AsyncMongoDB:
    def __init__(self, name="t"):
        self._db = mongomock.MongoClient()[name]

    def __getitem__(self, name):
        return _Collection(self._db[name])

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return _Collection(self._db[name])
