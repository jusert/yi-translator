"""共享运行时 (runtime)：把并发能力本身做成内核的一等公民。

为什么需要这一层
----------------
``TranslationScheduler`` 只调度**单篇文档内部**的块翻译，它的
``policy.concurrency`` 不跨越文档。谁要并发翻译多篇文档，就得自己在外部搭
信号量、队列、预热逻辑——这正是"失去多文件并发"和"重复预热变慢"的根因。

``KernelRuntime`` 把并发资源集中到一处，提供两种可复用能力：

1. **共享资源池**：一个 backend / glossary / cache 实例，被所有任务复用；
   ``ensure_ready()`` 幂等且只真正预热一次。
2. **可组合的并发原语**：
   - :class:`ConcurrencyGate` —— 有界并发闸门（带 active/peak 统计）
   - :func:`map_bounded` —— 有界并发、保序、可取消的通用 map
   - :class:`KernelRuntime` —— 组合上面两者，批量并发翻译多篇文档

调用方（Web 层 / CLI / 离线脚本）共享同一个 runtime，就共享同一套并发语义
与资源上限，无需各搭一套。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Sequence, TypeVar

from .ports import (
    DispatchPolicy,
    EventSink,
    Glossary,
    PageBlocks,
    TranslationBackend,
    TranslationCache,
    TranslationResult,
)
from .scheduling import TranslationScheduler
from .model_runtime import ModelRuntime

T = TypeVar("T")
R = TypeVar("R")


# --------------------------------------------------------------------------- 并发原语


class ConcurrencyGate:
    """有界并发闸门，带实时统计。

    ``async with gate:`` 进入即占用一个槽位，退出归还。可独立用于任何需要限流
    的场景（翻译、解析、IO），不依赖本内核的其他部分。
    """

    def __init__(self, limit: int):
        self.limit = max(1, int(limit))
        self._sem = asyncio.Semaphore(self.limit)
        self._active = 0
        self._peak = 0

    async def __aenter__(self) -> "ConcurrencyGate":
        await self._sem.acquire()
        self._active += 1
        if self._active > self._peak:
            self._peak = self._active
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._active -= 1
        self._sem.release()

    @property
    def active(self) -> int:
        return self._active

    @property
    def peak(self) -> int:
        return self._peak

    def stats(self) -> dict[str, int]:
        return {"limit": self.limit, "active": self._active, "peak": self._peak}


async def map_bounded(
    items: Sequence[T],
    worker: Callable[[T], Awaitable[R]],
    concurrency: int,
    *,
    should_cancel: Callable[[], bool] | None = None,
) -> list[R]:
    """有界并发地对每个 item 执行 ``worker``，结果按输入顺序返回。

    这是通用的"多文件并发"原语：把 N 个文档交给它，同时最多 ``concurrency``
    个在飞，任一任务异常不影响其余（异常会向上传播，但已完成任务不丢失）。

    ``should_cancel`` 为真时跳过后序未开始的任务，返回已完成的结果（对应位置
    为 ``worker`` 的返回类型，由调用方保证可空或自行处理）。
    """
    items = list(items)
    if not items:
        return []
    concurrency = max(1, min(concurrency, len(items)))
    results: list[R | None] = [None] * len(items)
    cancelled = should_cancel or (lambda: False)

    q: asyncio.Queue[tuple[int, T] | None] = asyncio.Queue()
    for i, item in enumerate(items):
        q.put_nowait((i, item))
    for _ in range(concurrency):
        q.put_nowait(None)

    async def consumer() -> None:
        while True:
            task = await q.get()
            if task is None:
                return
            i, item = task
            if cancelled():
                continue
            results[i] = await worker(item)

    workers = [asyncio.create_task(consumer()) for _ in range(concurrency)]
    try:
        await asyncio.gather(*workers)
    finally:
        for w in workers:
            if not w.done():
                w.cancel()
    return results  # type: ignore[return-value]


# --------------------------------------------------------------------------- 共享运行时


@dataclass
class RuntimeStats:
    """运行时资源快照。"""

    ready: bool
    gate: dict[str, int]
    policy: DispatchPolicy
    in_flight_docs: int = 0
    completed_docs: int = 0
    failed_docs: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "gate": dict(self.gate),
            "parallel": self.policy.concurrency,
            "in_flight_docs": self.in_flight_docs,
            "completed_docs": self.completed_docs,
            "failed_docs": self.failed_docs,
        }


class KernelRuntime:
    """共享并发资源核心。

    参数
    ----
    backend          翻译后端（协议），必填。所有任务共享这一个实例。
    glossary/cache   术语表与缓存，共享。
    error_types      后端错误类型桥接（Web 层传 llm 的三类）。
    max_concurrent_docs  全局最多同时翻译几篇文档（对应 llama-server 的 -np 槽位）。
    policy           每篇文档内的块级调度策略（concurrency = IN_JOB）。
    """

    def __init__(
        self,
        backend: TranslationBackend,
        glossary: Glossary | None = None,
        cache: TranslationCache | None = None,
        error_types: Any = None,
        *,
        max_concurrent_docs: int = 2,
        policy: DispatchPolicy | None = None,
        max_inflight_requests: int | None = None,
    ):
        self.backend = backend if isinstance(backend, ModelRuntime) else ModelRuntime(
            backend, max_inflight_requests or max_concurrent_docs)
        if error_types is None:
            self.scheduler = TranslationScheduler(self.backend, glossary, cache)
        else:
            self.scheduler = TranslationScheduler(self.backend, glossary, cache, error_types=error_types)
        self.policy = policy or DispatchPolicy()
        self.gate = ConcurrencyGate(max_concurrent_docs)
        self._ready = False
        self._ready_lock = asyncio.Lock()
        self._completed = 0
        self._failed = 0

    # -- 预热 ---------------------------------------------------------------

    @property
    def ready(self) -> bool:
        return self._ready

    def invalidate(self) -> None:
        """后端被替换/重启（如切换模型档位）后调用，使预热标记失效。

        下次 ``ensure_ready()`` 会重新初始化，避免用旧后端的"已就绪"状态
        服务新模型。
        """
        self.backend.invalidate()
        self._ready = False

    async def ensure_ready(self) -> None:
        """幂等预热：无论多少任务并发调用，后端只真正初始化一次。"""
        if self._ready:
            return
        async with self._ready_lock:
            if self._ready:
                return
            await self.backend.ensure_ready()
            self._ready = True

    # -- 单篇文档 -----------------------------------------------------------

    async def translate_document(
        self,
        pages: Iterable[PageBlocks],
        target: str,
        *,
        on_event: EventSink | None = None,
        policy: DispatchPolicy | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> list[TranslationResult]:
        """并发翻译一篇文档的所有页，占用一个全局闸门槽位。

        返回顺序与输入页顺序一致；每页的块译文已就地写回。
        """
        await self.ensure_ready()
        eff = policy or self.policy
        results: list[TranslationResult] = []
        async with self.gate:
            for page in pages:
                page_results = await self.scheduler.translate_page(
                    page,
                    target,
                    on_event=on_event,
                    policy=eff,
                    should_cancel=should_cancel,
                    ensure_backend=False,  # 已由本 runtime 统一预热
                )
                results.extend(page_results)
        return results

    # -- 多篇文档并发 -------------------------------------------------------

    async def translate_documents(
        self,
        documents: Sequence[Iterable[PageBlocks]],
        target: str,
        *,
        on_event: EventSink | None = None,
        policy: DispatchPolicy | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> list[list[TranslationResult]]:
        """并发翻译多篇文档，返回与输入文档顺序一致的结果列表。

        这是"多文件并发"的核心入口：N 篇文档通过 ``map_bounded`` 有界并发，
        每篇再经 ``gate`` 占用全局槽位，底层共享一个后端/缓存。预热只做一次。
        """
        await self.ensure_ready()
        eff = policy or self.policy

        async def one(doc: Iterable[PageBlocks]) -> list[TranslationResult]:
            try:
                out = await self.translate_document(
                    doc, target, on_event=on_event, policy=eff, should_cancel=should_cancel
                )
                self._completed += 1
                return out
            except asyncio.CancelledError:
                raise
            except Exception:
                self._failed += 1
                raise

        return await map_bounded(
            documents,
            one,
            self.gate.limit,
            should_cancel=should_cancel,
        )

    # -- 观测 ---------------------------------------------------------------

    def stats(self) -> dict[str, Any]:
        result = RuntimeStats(
            ready=self._ready,
            gate=self.gate.stats(),
            policy=self.policy,
            in_flight_docs=self.gate.active,
            completed_docs=self._completed,
            failed_docs=self._failed,
        ).as_dict()
        result["requests"] = self.backend.stats()
        return result
