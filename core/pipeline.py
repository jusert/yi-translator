"""Bounded streaming stages. Reliable branches share backpressure by design.

Optional lossy branches must opt into best_effort; use durable artifact references
and a separate workflow for lossless consumers which must lag independently.
"""
from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field
from typing import Any, AsyncIterable, AsyncIterator, Awaitable, Callable, Generic, Iterable, Protocol, TypeVar

T = TypeVar('T')
R = TypeVar('R')


@dataclass
class Packet(Generic[T]):
    job_id: str
    seq: int
    payload: T
    meta: dict[str, Any] = field(default_factory=dict)


class Channel(Generic[T]):
    """Single producer (or externally coordinated producers), multiple consumers.

    Closing never needs a queue slot; all consumers drain queued items then exit.
    """
    def __init__(self, cap=8, name=''):
        from collections import deque
        self.cap = max(1, int(cap))
        self.name = name
        self._items = deque()
        self._changed = asyncio.Condition()
        self._ended = False
        self._peak = 0
        self.dropped = 0

    async def put(self, item):
        async with self._changed:
            await self._changed.wait_for(lambda: self._ended or len(self._items) < self.cap)
            if self._ended:
                raise RuntimeError(f'通道 {self.name} 已关闭')
            self._items.append(item)
            self._peak = max(self._peak, len(self._items))
            self._changed.notify_all()

    async def try_put(self, item):
        async with self._changed:
            if self._ended:
                raise RuntimeError(f'通道 {self.name} 已关闭')
            if len(self._items) >= self.cap:
                self.dropped += 1
                return False
            self._items.append(item)
            self._peak = max(self._peak, len(self._items))
            self._changed.notify_all()
            return True

    async def end(self):
        async with self._changed:
            self._ended = True
            self._changed.notify_all()

    async def __aiter__(self):
        while True:
            async with self._changed:
                await self._changed.wait_for(lambda: self._items or self._ended)
                if not self._items:
                    return
                item = self._items.popleft()
                self._changed.notify_all()
            yield item

    def stats(self):
        return dict(name=self.name, cap=self.cap, size=len(self._items), peak=self._peak,
                    ended=self._ended, dropped=self.dropped)


@dataclass
class PipelineContext:
    job_id: str = ''
    emit: Callable[..., None] = lambda *_a, **_kw: None
    should_cancel: Callable[[], bool] = lambda: False


class Stage(Protocol):
    name: str
    async def run(self, src, out, ctx): ...


def _check(ctx):
    if ctx.should_cancel():
        raise asyncio.CancelledError()


async def _run_workers(make_coro, n):
    async with asyncio.TaskGroup() as tg:
        for _ in range(max(1, int(n))):
            tg.create_task(make_coro())


@dataclass
class FuncStage(Generic[T, R]):
    name: str
    fn: Callable[[T, PipelineContext], Awaitable[R | None]]
    workers: int = 1

    async def run(self, src, out, ctx):
        if out is None:
            raise ValueError(f'Stage {self.name} 需要 out 通道')
        async def worker():
            async for item in src:
                _check(ctx)
                result = await self.fn(item, ctx)
                if result is not None:
                    await out.put(result)
        await _run_workers(worker, self.workers)
        await out.end()


@dataclass
class AggregateStage(Generic[T, R]):
    name: str
    fn: Callable[[list[T], PipelineContext], Awaitable[R | None]]
    workers: int = 1
    max_items: int = 10000

    async def run(self, src, out, ctx):
        collected = []
        async for item in src:
            _check(ctx)
            if len(collected) >= self.max_items:
                raise ValueError('聚合输入过大，请使用产物引用或分层聚合')
            collected.append(item)
        if collected and all(isinstance(x, Packet) for x in collected):
            if len({x.job_id for x in collected}) != 1:
                raise ValueError('一次聚合只能处理同一文档')
            collected.sort(key=lambda x: x.seq)
        _check(ctx)
        result = await self.fn(collected, ctx)
        if result is not None and out is not None:
            await out.put(result)
        if out is not None:
            await out.end()


@dataclass
class Sink(Generic[T]):
    name: str
    fn: Callable[[T, PipelineContext], Awaitable[None]]
    workers: int = 1

    async def run(self, src, out, ctx):
        async def worker():
            async for item in src:
                _check(ctx)
                await self.fn(item, ctx)
        await _run_workers(worker, self.workers)


class FanOut(Generic[T]):
    def __init__(self, name='fanout'):
        self.name = name

    async def run(self, src, outs, ctx, *, best_effort=()):
        async for item in src:
            _check(ctx)
            for out in outs:
                value = copy.deepcopy(item)
                if out in best_effort:
                    await out.try_put(value)
                else:
                    await out.put(value)
        for out in outs:
            await out.end()


class Pipeline:
    def __init__(self, name=''):
        self.name = name
        self._nodes = []
        self.channels = []
        self._used = False

    def channel(self, cap=8, name=''):
        ch = Channel(cap, name)
        self.channels.append(ch)
        return ch

    def add(self, stage, src, out=None):
        self._nodes.append(lambda ctx: stage.run(src, out, ctx))
        return self

    def tee(self, src, outs, *, best_effort=()):
        self._nodes.append(lambda ctx: FanOut().run(src, outs, ctx, best_effort=best_effort))
        return self

    def sink(self, stage, src):
        return self.add(stage, src)

    async def run(self, source, items: Iterable[T] | AsyncIterable[T], ctx=None):
        if self._used:
            raise RuntimeError('Pipeline 是单次运行对象，请为新任务创建新实例')
        self._used = True
        ctx = ctx or PipelineContext()
        if source not in self.channels:
            self.channels.append(source)

        async def feed():
            if isinstance(items, AsyncIterable):
                async for item in items:
                    _check(ctx)
                    await source.put(item)
            else:
                for item in items:
                    _check(ctx)
                    await source.put(item)
            await source.end()

        parent = asyncio.current_task()
        async def watch_cancel():
            while True:
                if ctx.should_cancel():
                    parent.cancel()
                    return
                await asyncio.sleep(0.025)

        watch = asyncio.create_task(watch_cancel())
        try:
            async with asyncio.TaskGroup() as tg:
                tg.create_task(feed())
                for node in self._nodes:
                    tg.create_task(node(ctx))
            _check(ctx)
        finally:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)
            if hasattr(items, 'aclose'):
                await items.aclose()

    def stats(self):
        return dict(name=self.name, channels=[c.stats() for c in self.channels])
