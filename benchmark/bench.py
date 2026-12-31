#!/usr/bin/env python3
"""译阅性能基准：复现 BENCHMARK.md 中的解析/翻译/缓存耗时数据。

用法（需使用项目虚拟环境解释器，如 ./.venv/bin/python）::

    # 解析基准，不需要 LLM 服务
    python benchmark/bench.py --mode parse

    # 翻译基准，需要隔离的 llama-server（见 BENCHMARK.md 第 7 节）
    LLAMA_URL=http://127.0.0.1:8093 python benchmark/bench.py --mode translate

    # 缓存命中基准
    DOC_TRANSLATOR_DATA_DIR=/tmp/yi-bench/data python benchmark/bench.py --mode cache

    # 全部
    python benchmark/bench.py --mode all

    # 自定义输出目录
    python benchmark/bench.py --mode parse --out /tmp/bench-out

输出为 JSON，与 benchmark/*.json 同结构，便于跨机器/跨配置对比。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pymupdf  # noqa: E402
from yi.domain import docparse  # noqa: E402
# 与 BENCHMARK.md 第 1 节一致的论文材料
PARSE_TARGETS = [
    (ROOT / "samples/sample-paper.pdf", "sample-paper"),
    (ROOT / "data/uploads/1398ce4ec0.pdf", "2409-1398"),
    (ROOT / "data/uploads/e63f0f9639.pdf", "2609-e63f"),
    (ROOT / "data/uploads/896ecb1671.pdf", "2207-896e"),
    (ROOT / "data/uploads/f2ea638307.pdf", "2607-f2ea"),
    (ROOT / "samples/sample-scan.pdf", "sample-scan"),
]

# 翻译样本：覆盖短/中/长三种典型块
TRANSLATE_SAMPLES = {
    "短(作者行)": "Patrick Lewis, Ethan Perez, Aleksandra Piktus, and Fabio Petroni",
    "中(摘要句)": (
        "We explore a general-purpose fine-tuning recipe for retrieval-augmented "
        "generation (RAG), which combines pre-trained parametric and "
        "non-parametric memory for language generation."
    ),
    "长(正文段)": (
        "Large pre-trained language models have been shown to store factual "
        "knowledge in their parameters, yet they remain limited in their ability "
        "to access and precisely manipulate knowledge. We find that RAG models "
        "generate more specific, diverse and factual language than a "
        "state-of-the-art parametric-only baseline."
    ),
}


def bench_parse(out: Path) -> dict:
    """逐页测量 渲染 / 文本提取 / OCR 三段耗时（毫秒）。"""
    png_dir = out / "_pages"
    png_dir.mkdir(parents=True, exist_ok=True)
    results: dict = {}
    for path, label in PARSE_TARGETS:
        if not path.exists():
            print(f"[skip] 材料不存在: {path}")
            continue
        doc = pymupdf.open(str(path))
        n = doc.page_count
        render_t, extract_t, ocr_t, blocks_per_page = [], [], [], []
        ocr_pages = 0
        for i in range(n):
            page = doc[i]
            png = png_dir / f"{label}-{i:03d}.png"
            t0 = time.perf_counter()
            pix = page.get_pixmap(matrix=pymupdf.Matrix(1.8, 1.8), alpha=False)
            pix.save(str(png))
            t1 = time.perf_counter()
            blocks, _figs = docparse.extract_text_blocks(page, return_figures=True)
            t2 = time.perf_counter()
            total_chars = sum(len(b["text"]) for b in blocks)
            if total_chars < 30:
                ob = docparse.ocr_page_blocks(str(png), pix.width, pix.height)
                if sum(len(b["text"]) for b in ob) > total_chars:
                    blocks = ob
                    ocr_pages += 1
            t3 = time.perf_counter()
            render_t.append(t1 - t0)
            extract_t.append(t2 - t1)
            ocr_t.append(t3 - t2)
            blocks_per_page.append(len(blocks))
        doc.close()
        results[label] = {
            "pages": n,
            "ocr_pages": ocr_pages,
            "render_mean": round(statistics.mean(render_t) * 1000, 1),
            "extract_mean": round(statistics.mean(extract_t) * 1000, 1),
            "ocr_mean_all": round(statistics.mean(ocr_t) * 1000, 1),
            "total_mean": round(
                (statistics.mean(render_t) + statistics.mean(extract_t)
                 + statistics.mean(ocr_t)) * 1000, 1
            ),
            "total_sum": round(
                (sum(render_t) + sum(extract_t) + sum(ocr_t)) * 1000, 1
            ),
            "blocks": sum(blocks_per_page),
            "blocks_per_page": round(statistics.mean(blocks_per_page), 1),
            "render_max": round(max(render_t) * 1000, 1),
        }
        r = results[label]
        print(
            f"{label:16} 页={n:2} OCR={ocr_pages:2} 块={r['blocks']:4} | "
            f"渲染={r['render_mean']:6.1f} 提取={r['extract_mean']:6.1f} "
            f"OCR={r['ocr_mean_all']:6.1f} | 页均={r['total_mean']:6.1f}ms "
            f"全篇={r['total_sum'] / 1000:5.2f}s"
        )
    return results


async def bench_translate() -> dict:
    """测量冷启动、单块耗时（按长度）、并发吞吐（需 LLAMA_URL）。"""
    from yi.domain import llm

    async def one(text: str) -> tuple[float, int]:
        t0 = time.perf_counter()
        parts: list[str] = []

        async def on_delta(d: str) -> None:
            parts.append(d)

        res = await llm.translate_stream(text, "zh", [], on_delta)
        return time.perf_counter() - t0, len(res)

    out: dict = {}
    first_t, _ = await one(TRANSLATE_SAMPLES["中(摘要句)"])
    out["cold_first"] = round(first_t * 1000, 1)

    for name, text in TRANSLATE_SAMPLES.items():
        ts = []
        for _ in range(3):
            t, _ = await one(text)
            ts.append(t)
        out[name] = round(statistics.mean(ts) * 1000, 1)

    async def batch(n: int, text: str) -> float:
        t0 = time.perf_counter()
        await asyncio.gather(*(one(text) for _ in range(n)))
        return time.perf_counter() - t0

    for n in (1, 2, 4, 8):
        t = await batch(n, TRANSLATE_SAMPLES["中(摘要句)"])
        out[f"batch{n}"] = round(t, 2)
        out[f"batch{n}_perblock"] = round(t / n * 1000, 1)
    await llm.close_client()
    return out


def bench_cache() -> dict:
    """测量缓存命中耗时（1000 次取均值）。"""
    from yi.domain import llm

    llm.init_cache()
    text = TRANSLATE_SAMPLES["中(摘要句)"]
    key = llm.cache_key(text, "zh", llm.glossary_hash([]), model_id=llm.MODEL_ID)
    llm.cache_put(key, text, "我们用一种通用的微调方法来做检索增强生成。", model_id=llm.MODEL_ID)
    n = 1000
    t0 = time.perf_counter()
    for _ in range(n):
        v = llm.cache_get(key)
    per = (time.perf_counter() - t0) / n * 1000
    return {"cache_hit_ms": round(per, 4), "n": n, "hit": bool(v)}


def main() -> None:
    ap = argparse.ArgumentParser(description="译阅性能基准")
    ap.add_argument("--mode", choices=["parse", "translate", "cache", "all"], default="all")
    ap.add_argument("--out", default=str(ROOT / "benchmark"), help="JSON 输出目录")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    if args.mode in ("parse", "all"):
        data = bench_parse(out)
        (out / "parse.json").write_text(json.dumps(data, ensure_ascii=False, indent=2))
        print(f"→ 已写入 {out / 'parse.json'}")
    if args.mode in ("translate", "all"):
        data = asyncio.run(bench_translate())
        (out / "translate.json").write_text(json.dumps(data, ensure_ascii=False, indent=2))
        print(json.dumps(data, ensure_ascii=False, indent=2))
        print(f"→ 已写入 {out / 'translate.json'}")
    if args.mode in ("cache", "all"):
        data = bench_cache()
        print(json.dumps(data, ensure_ascii=False, indent=2))
        (out / "cache.json").write_text(json.dumps(data, ensure_ascii=False, indent=2))
        print(f"→ 已写入 {out / 'cache.json'}")


if __name__ == "__main__":
    main()
