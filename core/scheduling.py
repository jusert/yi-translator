"""翻译调度内核 (scheduling)。

这是"翻译调度"的凝练实现：把文本块按策略调度到翻译后端，处理流式增量、
分块、截断重试、临时错误退避、缓存命中与表格单元格，并通过事件回调上报进度。

设计要点
--------
* **不依赖 Job / FastAPI / data 目录**：只认识 :class:`~core.ports.Block`、
  :class:`~core.ports.TranslationBackend` 和事件回调，可独立复用。
* **策略可注入**：:class:`~core.ports.DispatchPolicy` 集中管理并发数、重试次数、
  缓存开关；不同场景可组合不同策略。
* **后端可插拔**：所有 LLM 调用都经 ``backend`` 协议；后端抛出的错误类型由
  ``error_types`` 注入（默认取 adapters 的 llm 错误类），调度逻辑不 import llm。

被谁复用
--------
Web 层 ``jobs.py`` 持有一个 ``TranslationScheduler``，把原来的块翻译逻辑委托
给它，自己只保留状态机/持久化/SSE。离线脚本可直接构造调度器批量翻译。
"""
from __future__ import annotations

import asyncio
import random
import logging
import time
from typing import Any, Callable, Mapping, Sequence

from .ports import (
    Block,
    DispatchPolicy,
    EventSink,
    Glossary,
    PageBlocks,
    TranslationBackend,
    TranslationCache,
    TranslationEventSink,
    TranslationResult,
)

# 错误分类类型：由构造参数注入；这里给一个不依赖 llm 的兜底定义，
# 保证内核即使脱离 adapters 也能独立 import 与运行。
class _TruncatedError(RuntimeError):
    def __init__(self, partial: str = ""):
        super().__init__("输出被截断")
        self.partial = partial


class _TransientError(RuntimeError):
    pass


class _PermanentError(RuntimeError):
    pass


class _ErrorTypes:
    """默认错误类型容器；adapters 会传入 llm 的真实错误类。"""

    Truncated = _TruncatedError
    Transient = _TransientError
    Permanent = _PermanentError


class TranslationScheduler:
    """翻译调度内核。

    参数
    ----
    backend    翻译后端（协议），必填。
    glossary   术语表（协议），缺省用空术语表。
    cache      译文缓存（协议），缺省不缓存。
    error_types 后端错误类型容器，缺省用内核内置类型；Web 层传 llm 的错误类，
                以保证重试分类与现有行为一致。
    """

    def __init__(
        self,
        backend: TranslationBackend,
        glossary: Glossary | None = None,
        cache: TranslationCache | None = None,
        error_types: Any = _ErrorTypes,
    ):
        self.backend = backend
        self.glossary = glossary or _EmptyGlossary()
        self.cache = cache
        self.error_types = error_types

    # ------------------------------------------------------------------ public

    async def translate_page(
        self,
        page: PageBlocks,
        target: str,
        *,
        on_event: EventSink | None = None,
        policy: DispatchPolicy | None = None,
        should_cancel: Callable[[], bool] | None = None,
        ensure_backend: bool = True,
    ) -> list[TranslationResult]:
        """并发翻译一页内的所有块，返回与 ``page.blocks`` 顺序一致的结果。

        会原地把译文写回每个 block（``dst`` / ``status`` / ``cached`` 等字段），
        因此 Web 层拿到的是与现有一致的可持久化块结构。

        ``ensure_backend`` 默认每次都确认后端就绪（独立使用安全）；批量场景由
        ``KernelRuntime`` 统一预热后传 False，避免每页重复探测。
        """
        policy = policy or DispatchPolicy()
        emit = on_event or (lambda *_a, **_kw: None)
        cancelled = should_cancel or (lambda: False)
        if ensure_backend:
            await self.backend.ensure_ready()

        pending = [
            b for b in page.blocks
            if not b.get("hidden") and b.get("status") == "pending"
        ]
        results: list[TranslationResult | None] = [None] * len(page.blocks)
        index_of = {id(b): i for i, b in enumerate(page.blocks)}

        queue: asyncio.Queue[Block | None] = asyncio.Queue()
        for b in pending:
            queue.put_nowait(b)
        for _ in range(policy.concurrency):
            queue.put_nowait(None)

        async def worker() -> None:
            while True:
                block = await queue.get()
                if block is None:
                    return
                if cancelled():
                    return
                result = await self.translate_block(
                    block, target, on_event=emit, policy=policy, should_cancel=cancelled
                )
                idx = index_of.get(id(block))
                if idx is not None:
                    results[idx] = result

        workers = [asyncio.create_task(worker()) for _ in range(policy.concurrency)]
        try:
            await asyncio.gather(*workers)
        finally:
            for w in workers:
                if not w.done():
                    w.cancel()

        return [r for r in results if r is not None]

    async def translate_block(
        self,
        block: Block,
        target: str,
        *,
        on_event: EventSink | None = None,
        policy: DispatchPolicy | None = None,
        should_cancel: Callable[[], bool] | None = None,
        force: bool = False,
        model_id: str | None = None,
        glossary_snapshot=None,
    ) -> TranslationResult:
        """翻译单个块；就地更新 block 并返回结果。

        处理三类块：
        * ``translate is False`` 的保留块 → 原样保留（kept），不调用后端；
        * 表格块 → 逐单元格翻译，拼回 ``dst``；
        * 普通文本块 → 流式翻译 + 缓存。
        """
        policy = policy or DispatchPolicy()
        emit = on_event or (lambda *_a, **_kw: None)
        cancelled = should_cancel or (lambda: False)
        bid = block.get("id", "")
        use_force = force or bool(block.get("_force", False))
        mid = model_id or self.backend.model_id

        # 保留块：数字/公式/URL 等，原样保留不送模型。
        if block.get("translate") is False:
            return self._keep_block(block, emit)

        # 表格块。
        if block.get("kind") == "table" and isinstance(block.get("table"), dict):
            return await self._translate_table(
                block, target, emit, policy, cancelled, use_force, mid, glossary_snapshot
            )

        # 普通文本块。
        emit("start", id=bid)
        terms, gl_hash = glossary_snapshot or self._glossary_snapshot()
        key = self._make_key(block.get("src", ""), target, gl_hash, mid)

        cached = None
        if self.cache is not None and policy.use_cache and not use_force:
            cached = await self._cache_get(key)
        if cached is not None:
            block.update(dst=cached, status="done", cached=True, error="", kept=False)
            emit("done", id=bid, text=cached, cached=True)
            return TranslationResult(dst=cached, cached=True)

        sep = "" if target in ("zh", "ja") else " "
        try:
            text = await self._translate_text(
                block, block.get("src", ""), target, terms, sep, emit, policy, cancelled, bid
            )
            if not text:
                raise self.error_types.Permanent("模型未返回译文")
            block.update(dst=text, status="done", cached=False, error="", kept=False)
            if self.cache is not None and policy.use_cache:
                await self._cache_put(key, block.get("src", ""), text, mid)
            emit("done", id=bid, text=text, cached=False)
            return TranslationResult(dst=text)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            block.update(status="error", error=str(e))
            emit("fail", id=bid, error=str(e))
            return TranslationResult(dst="", error=str(e))

    # ------------------------------------------------------------------ text

    async def _translate_text(
        self,
        block: Block,
        src: str,
        target: str,
        terms: Sequence[Mapping[str, str]],
        sep: str,
        emit: EventSink,
        policy: DispatchPolicy,
        cancelled: Callable[[], bool],
        bid: str,
    ) -> str:
        """把一段文本分块流式翻译，带截断重试与临时错误退避。"""
        chunks = self.backend.split_chunks(src)
        attempts = 0
        split_retry = False

        async def one_round(chunk_list: list[str]) -> str:
            full = ""
            prev_tail = ""

            async def on_delta(d: str) -> None:
                nonlocal full
                full += d
                block["status"] = "streaming"
                block["dst"] = full
                emit("delta", id=bid, d=d)

            for k, ch in enumerate(chunk_list):
                if cancelled():
                    raise asyncio.CancelledError()
                if k > 0 and sep:
                    full += sep
                    emit("delta", id=bid, d=sep)
                ctx = prev_tail if (k > 0 and prev_tail) else None
                part = await self.backend.translate_stream(
                    ch, target, terms, on_delta, context=ctx
                )
                prev_tail = (part or "")[-180:]
            return full.strip()

        while True:
            try:
                return await one_round(chunks)
            except self.error_types.Truncated:
                if split_retry or len(src) < policy.split_retry_min_len:
                    raise self.error_types.Permanent("译文被截断：请缩短该段落或增大上下文设置")
                split_retry = True
                max_len = max(100, min(320, max(120, len(src) // 2)))
                chunks = self.backend.split_chunks(src, max_len)
                block.update(status="pending", dst="")
                emit("start", id=bid)
                continue
            except self.error_types.Transient as e:
                attempts += 1
                if attempts > policy.transient_retries:
                    raise self.error_types.Permanent(
                        f"重试 {policy.transient_retries} 次后仍失败：{e}"
                    ) from e
                if cancelled():
                    raise asyncio.CancelledError()
                delay = policy.retry_base_delay * (2 ** (attempts - 1)) + random.random() * 0.4
                await asyncio.sleep(delay)
                if cancelled():
                    raise asyncio.CancelledError()
                block.update(status="pending", dst="")
                emit("start", id=bid)
                continue

    # ------------------------------------------------------------------ table

    def _table_dst_text(self, cells: list[dict]) -> str:
        rows: dict[int, list[str]] = {}
        for c in sorted(cells, key=lambda x: (int(x.get("r", 0)), int(x.get("c", 0)))):
            val = str(c.get("dst") or c.get("src") or "").strip()
            if val:
                rows.setdefault(int(c.get("r", 0)), []).append(val)
        return "\n".join(" | ".join(vals) for _, vals in sorted(rows.items()) if vals)

    async def _translate_table(
        self,
        block: Block,
        target: str,
        emit: EventSink,
        policy: DispatchPolicy,
        cancelled: Callable[[], bool],
        force: bool,
        model_id: str,
        glossary_snapshot=None,
    ) -> TranslationResult:
        bid = block.get("id", "")
        tbl = block["table"]
        cells = [c for c in (tbl.get("cells") or []) if isinstance(c, dict)]
        if not cells:
            err = "表格没有可识别的单元格"
            block.update(status="error", error=err)
            emit("fail", id=bid, error=err)
            return TranslationResult(dst="", error=err)

        terms, gl_hash = glossary_snapshot or self._glossary_snapshot()
        key_src = "\n".join(
            f"{c.get('r')}:{c.get('c')}:{c.get('src', '')}"
            for c in cells if c.get("translate") and c.get("src")
        ) or block.get("src", "")
        key = self._make_key("table-v2\0" + key_src, target, gl_hash, model_id)
        resume_cells = block.get("status") in ("error", "pending")

        block.update(status="streaming", dst="", error="", cached=False, kept=False)
        emit("start", id=bid)

        # 缓存命中：还原整张表的单元格映射。
        cached_raw = None
        if self.cache is not None and policy.use_cache and not force:
            cached_raw = await self._cache_get(key)
        if cached_raw:
            import json
            try:
                mapping = json.loads(cached_raw)
            except Exception:
                mapping = None
            if isinstance(mapping, dict):
                for c in cells:
                    ck = f"{c.get('r')}:{c.get('c')}"
                    if c.get("translate") and ck in mapping:
                        c["dst"] = str(mapping[ck])
                        c["kept"] = False
                    else:
                        c["dst"] = c.get("src", "")
                        c["kept"] = True
                    c["status"] = "done"
                    c.pop("error", None)
                final = self._table_dst_text(cells)
                block.update(dst=final, status="done", cached=True, error="", kept=False)
                emit("done", id=bid, text=final, cached=True, table=tbl)
                return TranslationResult(dst=final, cached=True)

        # 逐单元格翻译。
        try:
            sep = "" if target in ("zh", "ja") else " "
            for c in cells:
                r, col = c.get("r", 0), c.get("c", 0)
                c.pop("error", None)
                if not c.get("src"):
                    c.update(dst="", status="done", kept=True)
                    continue
                if not c.get("translate"):
                    c.update(dst=c.get("src", ""), status="done", kept=True)
                    continue
                cell_src = str(c.get("src", ""))
                cell_key = self._make_key("cell-v1\0" + cell_src, target, gl_hash, model_id)
                if c.get("status") == "done" and c.get("_translation_key") == cell_key and (not force or resume_cells):
                    emit("cell", id=bid, r=r, c=col, text=c.get("dst", ""))
                    continue
                cell_cached = await self._cache_get(cell_key) if self.cache and policy.use_cache and not force else None
                c.update(status="streaming", dst="", kept=False)
                try:
                    out = cell_cached if cell_cached is not None else await self._translate_cell(
                        str(c.get("src", "")), target, terms, sep, policy, cancelled
                    )
                    if not out:
                        raise self.error_types.Permanent("模型未返回译文")
                    c.update(dst=out, status="done", kept=False, _translation_key=cell_key)
                    if cell_cached is None and self.cache and policy.use_cache:
                        await self._cache_put(cell_key, cell_src, out, model_id)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    c.update(status="error", error=str(e))
                    raise
                emit("cell", id=bid, r=r, c=col, text=c.get("dst", ""))
            final = self._table_dst_text(cells)
            if self.cache is not None and policy.use_cache:
                import json
                cache_map = {
                    f"{c.get('r')}:{c.get('c')}": c.get("dst", "")
                    for c in cells if c.get("translate")
                }
                await self._cache_put(key, key_src, json.dumps(cache_map, ensure_ascii=False), model_id)
            block.update(dst=final, status="done", cached=False, error="", kept=False)
            emit("done", id=bid, text=final, cached=False, table=tbl)
            return TranslationResult(dst=final)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            block.update(status="error", error=str(e))
            emit("fail", id=bid, error=str(e), table=tbl)
            return TranslationResult(dst="", error=str(e))

    async def _translate_cell(
        self,
        src: str,
        target: str,
        terms: Sequence[Mapping[str, str]],
        sep: str,
        policy: DispatchPolicy,
        cancelled: Callable[[], bool],
    ) -> str:
        """翻译单个表格单元格（无逐 token 事件）。"""
        async def noop(_d: str) -> None:
            return None

        chunks = self.backend.split_chunks(src)
        attempts = 0
        split_retry = False

        async def one_round(chunk_list: list[str]) -> str:
            full = ""
            prev_tail = ""
            for k, ch in enumerate(chunk_list):
                if cancelled():
                    raise asyncio.CancelledError()
                if k > 0 and sep:
                    full += sep
                ctx = prev_tail if (k > 0 and prev_tail) else None
                part = await self.backend.translate_stream(ch, target, terms, noop, context=ctx)
                prev_tail = (part or "")[-180:]
                full += part or ""
            return full.strip()

        while True:
            try:
                return await one_round(chunks)
            except self.error_types.Truncated:
                if split_retry or len(src) < policy.split_retry_min_len:
                    raise self.error_types.Permanent("译文被截断")
                split_retry = True
                max_len = max(100, min(320, max(120, len(src) // 2)))
                chunks = self.backend.split_chunks(src, max_len)
                continue
            except self.error_types.Transient as e:
                attempts += 1
                if attempts > policy.transient_retries:
                    raise self.error_types.Permanent(
                        f"重试 {policy.transient_retries} 次后仍失败：{e}"
                    ) from e
                if cancelled():
                    raise asyncio.CancelledError()
                await asyncio.sleep(policy.retry_base_delay * (2 ** (attempts - 1)) + random.random() * 0.4)
                if cancelled():
                    raise asyncio.CancelledError()
                continue

    # ------------------------------------------------------------------ helpers

    def _keep_block(self, block: Block, emit: EventSink) -> TranslationResult:
        bid = block.get("id", "")
        tbl = block.get("table")
        if isinstance(tbl, dict):
            for c in tbl.get("cells") or []:
                c["dst"] = c.get("src", "")
                c["status"] = "done"
                c["kept"] = True
                c.pop("error", None)
        block.update(dst=block.get("src", ""), status="done", cached=False, error="", kept=True)
        emit("start", id=bid)
        emit("done", id=bid, text=block.get("dst", ""), cached=False, kept=True,
             table=(tbl if isinstance(tbl, dict) else None))
        return TranslationResult(dst=block.get("dst", ""), kept=True)

    def _glossary_snapshot(self):
        snapshot = getattr(self.glossary, "snapshot", None)
        if snapshot:
            return snapshot()
        terms = self.glossary.terms()
        return terms, self.glossary.hash()

    async def _cache_get(self, key):
        try:
            if hasattr(self.cache, "aget"):
                return await self.cache.aget(key)
            return self.cache.get(key)
        except Exception:
            logging.getLogger(__name__).exception("缓存读取失败，继续推理")
            return None

    async def _cache_put(self, key, src, dst, model):
        try:
            if hasattr(self.cache, "aput"):
                await self.cache.aput(key, src, dst, model)
            else:
                self.cache.put(key, src, dst, model)
        except Exception:
            logging.getLogger(__name__).exception("缓存写入失败，已生成的译文仍然有效")

    def _make_key(self, src: str, target: str, gl_hash: str, model_id: str) -> str:
        if self.cache is not None:
            return self.cache.make_key(src, target, gl_hash, model_id)
        # 无缓存时仍需一个稳定 key 结构（不落盘），保持与协议一致。
        import hashlib
        raw = f"{model_id}|{target}|{gl_hash}|{src}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


class _EmptyGlossary:
    def terms(self) -> list[dict[str, str]]:
        return []

    def hash(self) -> str:
        return "none"
