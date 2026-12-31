"""默认适配器 (adapters)。

把项目现有的 ``llm.py``（本地 llama.cpp 服务、SQLite 缓存、术语表）包装成
:mod:`core.ports` 定义的协议。这样调度内核只面对干净的接口，不直接依赖 llm.py。

换后端示例（例如换成云端 API）：::

    class CloudBackend:
        @property
        def model_id(self): return "gpt-4o"
        async def ensure_ready(self): pass
        async def translate_stream(self, text, target, terms, on_delta, *, context=None):
            ...  # 调用云端 API，逐段 on_delta
        def split_chunks(self, text, max_len=650):
            return [text[i:i+max_len] for i in range(0, len(text), max_len)]

    scheduler = TranslationScheduler(CloudBackend(), Glossary())
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from yi.domain import docparse, llm


class LlmBackend:
    """默认翻译后端：委托 ``llm.translate_stream``（本地 llama-server）。

    复用了 llm.py 里已有的服务生命周期、流式解析、错误分类逻辑，因此行为与
    原调度器完全一致。只实现协议要求的四个成员。
    """

    @property
    def model_id(self) -> str:
        return llm.model_id_for_mode(llm.active_mode())

    async def ensure_ready(self) -> None:
        await llm.ensure_server()

    async def translate_stream(
        self,
        text: str,
        target: str,
        terms: Sequence[Mapping[str, str]],
        on_delta: Callable[[str], Any],
        *,
        context: str | None = None,
    ) -> str:
        return await llm.translate_stream(text, target, terms, on_delta, context=context)

    def split_chunks(self, text: str, max_len: int = 650) -> list[str]:
        return docparse.split_chunks(text, max_len)


class Glossary:
    """默认术语表：委托 ``llm.get_glossary`` / ``llm.glossary_hash``。"""

    def terms(self) -> list[dict[str, str]]:
        return llm.get_glossary()

    def hash(self) -> str:
        return llm.glossary_hash(self.terms())

    def snapshot(self):
        terms = self.terms()
        return terms, llm.glossary_hash(terms)


class NullGlossary:
    """空术语表：无需术语表/离线测试时使用。"""

    def terms(self) -> list[dict[str, str]]:
        return []

    def hash(self) -> str:
        return "none"


class LlmCache:
    """默认译文缓存：委托 ``llm.cache_*``。缓存键规则与现有实现一致。"""

    def make_key(self, src: str, target: str, gl_hash: str, model_id: str) -> str:
        return llm.cache_key(src, target, gl_hash, model_id=model_id)

    def get(self, key: str) -> str | None:
        return llm.cache_get(key)

    def put(self, key: str, src: str, dst: str, model_id: str) -> None:
        llm.cache_put(key, src, dst, model_id=model_id)

    async def aget(self, key: str) -> str | None:
        return await llm.cache_store().aget(key)

    async def aput(self, key: str, src: str, dst: str, model_id: str) -> None:
        await llm.cache_store().aput(key, src, dst, model_id)


# 后端错误类型统一从 llm 暴露，供调度内核做重试分类（无需 import llm 本身）。
LLMError = llm.LLMError
LLMTransientError = llm.LLMTransientError
LLMTruncatedError = llm.LLMTruncatedError

