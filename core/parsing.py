"""文档解析内核 (parsing)。

把项目现有的 ``docparse.py``（纯函数式 PDF 解析算法）包装成 :class:`~core.ports.DocumentParser`
协议实现。解析算法本身一行不改——本模块只负责：

1. 管理 PDF 文档的打开/关闭生命周期；
2. 逐页调用 ``docparse.parse_page``，把结果装进 :class:`~core.ports.PageBlocks`；
3. 提供 ``parse_document`` 便捷函数，供离线/脚本场景一次性解析。

可插拔性
--------
想换解析器（例如改用 OCR 云服务、改 PDF 库）时，实现一个返回
``DocumentParserContext`` 的 ``DocumentParser`` 即可，调度内核与 Web 层无需改动。
``MuPdfParser`` 是默认实现，内部委托 ``docparse``，因此与现有行为完全一致。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Iterator

import pymupdf

from yi.domain import docparse
from .ports import Block, DocumentParser, DocumentParserContext, PageBlocks


class _MuPdfDocument(DocumentParserContext):
    """``MuPdfParser.open()`` 返回的上下文：持有一个打开的 pymupdf 文档。"""

    def __init__(self, path: str, out_dir: Path, zoom: float):
        self._path = path
        self._out_dir = out_dir
        self._zoom = zoom
        self._doc: pymupdf.Document | None = None

    # -- lifecycle ---------------------------------------------------------
    def _ensure_open(self) -> pymupdf.Document:
        if self._doc is None:
            self._doc = pymupdf.open(self._path)
        return self._doc

    @property
    def page_count(self) -> int:
        return self._ensure_open().page_count

    def close(self) -> None:
        if self._doc is not None:
            try:
                self._doc.close()
            finally:
                self._doc = None

    def __enter__(self) -> "_MuPdfDocument":
        self._ensure_open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- parsing -----------------------------------------------------------
    def pages(self) -> Iterator[PageBlocks]:
        """逐页解析。惰性生成器：解析一页产出一页，调用方可流式消费。"""
        doc = self._ensure_open()
        for i in range(doc.page_count):
            meta, raw_blocks = docparse.parse_page(doc, i, self._out_dir, self._zoom)
            no = i + 1
            blocks: list[Block] = [_to_block(rb, no, k) for k, rb in enumerate(raw_blocks)]
            page_meta = {
                "no": no,
                "img": f"page-{no:03d}.png",
                "ocr": bool(meta.get("ocr")),
                "width": meta.get("width", 0),
                "height": meta.get("height", 0),
                "figures": meta.get("figures") or [],
            }
            yield PageBlocks(no=no, blocks=blocks, meta=page_meta)

    def parse_page(self, index: int) -> PageBlocks:
        """按需解析单页（0 基）。供增量解析/断点续跑场景使用。"""
        doc = self._ensure_open()
        meta, raw_blocks = docparse.parse_page(doc, index, self._out_dir, self._zoom)
        no = index + 1
        return PageBlocks(
            no=no,
            blocks=[_to_block(rb, no, k) for k, rb in enumerate(raw_blocks)],
            meta={
                "no": no,
                "img": f"page-{no:03d}.png",
                "ocr": bool(meta.get("ocr")),
                "width": meta.get("width", 0),
                "height": meta.get("height", 0),
                "figures": meta.get("figures") or [],
            },
        )


def _to_block(rb: dict, no: int, index: int) -> Block:
    """把 docparse 的原始块结构补全为内核/持久化的公共块结构。"""
    block: Block = {
        "id": f"p{no}b{index + 1}",
        "page": no,
        "src": rb.get("text", ""),
        "kind": rb.get("kind", "text"),
        "bbox": rb.get("bbox"),
        "size": rb.get("size"),
        "translate": bool(rb.get("translate", True)),
        "status": "pending",
        "dst": "",
        "cached": False,
        "error": "",
    }
    if rb.get("table"):
        block["table"] = rb["table"]
    return block


class MuPdfParser(DocumentParser):
    """默认文档解析器：基于 PyMuPDF + 项目现有 ``docparse`` 算法。

    ``out_dir`` 是页面 PNG 的输出目录；Web 层传 Job 目录，离线脚本可传任意目录。
    """

    def __init__(self, out_dir: str | Path, zoom: float = 1.8):
        self.out_dir = Path(out_dir)
        self.zoom = zoom

    def open(self, path: str) -> DocumentParserContext:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        return _MuPdfDocument(path, self.out_dir, self.zoom)


def parse_document(
    path: str,
    out_dir: str | Path,
    *,
    zoom: float = 1.8,
) -> list[PageBlocks]:
    """一次性解析整份文档，返回全部页。便捷函数，适合离线/脚本场景。

    Web 场景请用 ``MuPdfParser`` 的上下文 + ``pages()`` 生成器，以便流式推进度。
    """
    parser = MuPdfParser(out_dir, zoom=zoom)
    with parser.open(path) as doc:
        return list(doc.pages())


async def parse_document_async(path: str, out_dir: str | Path, *, zoom: float = 1.8) -> list[PageBlocks]:
    """Parse in an owning process; synchronous pages() is for synchronous callers."""
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor
    from functools import partial
    pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    future = asyncio.get_running_loop().run_in_executor(pool, partial(parse_document, path, out_dir, zoom=zoom))
    try:
        return await asyncio.shield(future)
    finally:
        await asyncio.to_thread(pool.shutdown, wait=True, cancel_futures=True)

