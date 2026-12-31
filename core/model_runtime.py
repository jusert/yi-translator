"""Shared request admission and cancellation-safe streaming request coalescing.

One instance belongs to one backend/model configuration. Pipelines and documents
share this object, never their own model weights or request semaphore.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any
from contextlib import asynccontextmanager


@dataclass
class _Flight:
    changed: asyncio.Condition = field(default_factory=asyncio.Condition)
    text: str = ""
    subscribers: int = 0
    task: asyncio.Task | None = None


class ModelRuntime:
    def __init__(self, backend, max_inflight: int = 2):
        self.backend = backend
        self.limit = max(1, int(max_inflight))
        self._slots = asyncio.Semaphore(self.limit)
        self._ready_lock = asyncio.Lock()
        self._ready = False
        self._flights: dict[str, _Flight] = {}
        self.active = self.peak = self.calls = self.shared = self.failed = 0
        self.queue_seconds = 0.0

    @property
    def model_id(self):
        return self.backend.model_id

    def split_chunks(self, text, max_len=650):
        return self.backend.split_chunks(text, max_len)

    def invalidate(self):
        if self.active or self._flights:
            raise RuntimeError("模型仍有请求，必须先排空再替换")
        self._ready = False

    async def ensure_ready(self):
        if not self._ready:
            async with self._ready_lock:
                if not self._ready:
                    await self.backend.ensure_ready()
                    self._ready = True

    @asynccontextmanager
    async def request(self):
        """Admission for any capability, including binary/audio streaming.

        Hold this context until inference/stream cleanup actually finishes.
        Translation additionally uses coalescing below; arbitrary capabilities
        are not deduplicated without their own complete request identity.
        """
        try:
            await self.ensure_ready()
            started = time.monotonic()
            async with self._slots:
                self.queue_seconds += time.monotonic() - started
                self.active += 1
                self.peak = max(self.peak, self.active)
                self.calls += 1
                try:
                    yield self.backend
                finally:
                    self.active -= 1
        except asyncio.CancelledError:
            raise
        except Exception:
            self.failed += 1
            self._ready = False
            raise

    async def translate_stream(self, text, target, terms, on_delta, *, context=None):
        key = json.dumps([self.model_id, text, target, terms, context],
                         ensure_ascii=False, sort_keys=True)
        flight = self._flights.get(key)
        if flight is None:
            flight = _Flight()
            self._flights[key] = flight

            async def execute():
                try:
                    async with self.request() as backend:
                        async def broadcast(piece):
                            async with flight.changed:
                                flight.text += piece
                                flight.changed.notify_all()
                        return await backend.translate_stream(
                            text, target, terms, broadcast, context=context)
                finally:
                    # Schedule after task completion, so waiters observe task.done().
                    asyncio.get_running_loop().call_soon(
                        lambda: asyncio.create_task(wake()))

            async def wake():
                async with flight.changed:
                    flight.changed.notify_all()

            flight.task = asyncio.create_task(execute())
        else:
            self.shared += 1
        flight.subscribers += 1
        offset = 0
        try:
            while True:
                async with flight.changed:
                    await flight.changed.wait_for(
                        lambda: len(flight.text) > offset or flight.task.done())
                    piece = flight.text[offset:]
                    offset = len(flight.text)
                    done = flight.task.done()
                if piece:
                    await on_delta(piece)
                if done:
                    return flight.task.result()
        finally:
            flight.subscribers -= 1
            if flight.subscribers == 0:
                if self._flights.get(key) is flight:
                    del self._flights[key]
                if not flight.task.done():
                    flight.task.cancel()
                await asyncio.gather(flight.task, return_exceptions=True)

    async def close(self):
        tasks = [f.task for f in self._flights.values() if f.task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._flights.clear()
        close = getattr(self.backend, "close", None)
        if close is not None:
            await close()

    def stats(self) -> dict[str, Any]:
        return dict(model_id=self.model_id, ready=self._ready, limit=self.limit,
                    active=self.active, peak=self.peak, calls=self.calls,
                    shared=self.shared, failed=self.failed,
                    waiting=max(0, len(self._flights) - self.active),
                    queue_seconds=round(self.queue_seconds, 3))
