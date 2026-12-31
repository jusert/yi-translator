"""Build a self-contained ZIP archive of a translated document for later viewing."""
from __future__ import annotations

import html
import json
import hashlib
import re
import time
import zipfile
from pathlib import Path


def safe_stem(name: str) -> str:
    stem = Path(name).stem or "document"
    stem = re.sub(r"[^\w\u4e00-\u9fff.\- ]+", "_", stem, flags=re.UNICODE).strip(" ._")
    return stem[:80] or "document"


def _blocks_by_page(blocks: list[dict]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for b in blocks:
        try:
            no = int(b.get("page", 0))
        except Exception:
            continue
        out.setdefault(no, []).append(b)
    for lst in out.values():
        lst.sort(key=lambda b: _bid_order(b.get("id", "")))
    return out


def _bid_order(bid: str) -> tuple[int, int]:
    m = re.match(r"p(\d+)b(\d+)$", bid or "")
    if m:
        return int(m.group(1)), int(m.group(2))
    return 0, 0


def _cell_text(c: dict, use_dst: bool) -> str:
    if use_dst:
        return str(c.get("dst") or c.get("src") or "")
    return str(c.get("src") or "")


def _table_grid(b: dict) -> tuple[int, int, dict[tuple[int, int], dict]]:
    tbl = b.get("table") or {}
    cells = [c for c in (tbl.get("cells") or []) if isinstance(c, dict)]
    rows = int(tbl.get("rows") or 0)
    cols = int(tbl.get("cols") or 0)
    for c in cells:
        rows = max(rows, int(c.get("r", 0)) + 1)
        cols = max(cols, int(c.get("c", 0)) + 1)
    grid = {}
    for c in cells:
        try:
            grid[(int(c.get("r", 0)), int(c.get("c", 0)))] = c
        except Exception:
            continue
    return rows, cols, grid


def _table_markdown(b: dict, use_dst: bool) -> list[str]:
    rows, cols, grid = _table_grid(b)
    if not rows or not cols:
        return []
    covered: set[tuple[int, int]] = set()
    matrix: list[list[str]] = []
    for r in range(rows):
        row_vals: list[str] = []
        for c in range(cols):
            if (r, c) in covered:
                continue
            cell = grid.get((r, c))
            if not cell:
                row_vals.append("")
                continue
            rs = max(1, int(cell.get("rowspan", 1) or 1))
            cs = max(1, int(cell.get("colspan", 1) or 1))
            for rr in range(r, min(rows, r + rs)):
                for cc in range(c, min(cols, c + cs)):
                    if rr == r and cc == c:
                        continue
                    covered.add((rr, cc))
            txt = _cell_text(cell, use_dst).replace("|", "\\|").replace("\n", "<br>")
            row_vals.append(txt)
        # Pad row to cols when merged cells were skipped; markdown tables need consistent width.
        while len(row_vals) < cols:
            row_vals.append("")
        matrix.append(row_vals[:cols])
    if not matrix:
        return []
    lines = ["| " + " | ".join(matrix[0]) + " |", "| " + " | ".join("---" for _ in range(cols)) + " |"]
    for mv in matrix[1:]:
        lines.append("| " + " | ".join(mv) + " |")
    return lines


def _table_html(b: dict) -> str:
    esc = html.escape
    rows, cols, grid = _table_grid(b)
    if not rows or not cols:
        return ""
    covered: set[tuple[int, int]] = set()
    out = ['<table class="tbl"><tbody>']
    for r in range(rows):
        out.append("<tr>")
        for c in range(cols):
            if (r, c) in covered:
                continue
            cell = grid.get((r, c))
            if not cell:
                out.append("<td></td>")
                continue
            rs = max(1, int(cell.get("rowspan", 1) or 1))
            cs = max(1, int(cell.get("colspan", 1) or 1))
            for rr in range(r, min(rows, r + rs)):
                for cc in range(c, min(cols, c + cs)):
                    if rr == r and cc == c:
                        continue
                    covered.add((rr, cc))
            attrs = ""
            if rs > 1:
                attrs += f' rowspan="{rs}"'
            if cs > 1:
                attrs += f' colspan="{cs}"'
            cls = []
            if cell.get("head") or r == 0:
                cls.append("th")
            if not cell.get("translate", True):
                cls.append("kept")
            if cls:
                attrs += f' class="{" ".join(cls)}"'
            txt = _cell_text(cell, True).strip()
            body = esc(txt).replace("\n", "<br>") if txt else ""
            out.append(f"<td{attrs}>{body}</td>")
        out.append("</tr>")
    out.append("</tbody></table>")
    return "".join(out)


def _markdown(snap: dict, bilingual: bool) -> str:
    lang = snap.get("target_lang", "")
    lines = [f"# {snap.get('filename', 'document')}", "", f"- 目标语言：{lang}"]
    blocks = snap.get("blocks") or []
    done_n = sum(1 for b in blocks if b.get("dst"))
    cached_n = sum(1 for b in blocks if b.get("dst") and b.get("cached"))
    failed_n = sum(1 for b in blocks if b.get("status") == "error")
    bits = [f"已译 {done_n} 段"]
    if cached_n:
        bits.append(f"缓存 {cached_n} 段")
    if failed_n:
        bits.append(f"失败 {failed_n} 段")
    lines.append("- 统计：" + "，".join(bits))
    lines.append(f"- 导出时间：{time.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("")
    by_page = _blocks_by_page(snap.get("blocks", []))
    for page in snap.get("pages", []):
        no = int(page.get("no", 0))
        lines.append(f"## 第 {no} 页")
        lines.append("")
        for b in by_page.get(no, []):
            if b.get("kind") == "table" and b.get("table"):
                if bilingual:
                    lines += ["**原文表格**", ""] + _table_markdown(b, False) + [""]
                    lines += ["**译文表格**", ""] + _table_markdown(b, True) + [""]
                else:
                    lines += _table_markdown(b, True) + [""]
                continue
            if bilingual:
                lines.append("**原文**")
                lines.append("")
                lines.append(b.get("src", ""))
                lines.append("")
                lines.append("**译文**")
                lines.append("")
                lines.append(b.get("dst", "") or "（未翻译）")
                lines.append("")
            else:
                dst = b.get("dst", "")
                if b.get("kind") == "heading":
                    lines.append(f"### {dst or b.get('src', '')}")
                else:
                    lines.append(dst or "（未翻译）")
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


ARCHIVE_CSS = """
:root{color-scheme:light dark;--bg:#f1faf4;--panel:#ffffff;--text:#102b1d;--muted:#526e5c;--line:#c4d9cc;--accent:#08783d;--soft:#e5f2e9}
@media (prefers-color-scheme:dark){:root{--bg:#07180f;--panel:#102b1d;--text:#f1faf4;--muted:#89a598;--line:#244b35;--accent:#19c76b;--soft:#153523}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.85 Inter,-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",system-ui,sans-serif}
header.top{position:sticky;top:0;z-index:5;background:var(--panel);border-bottom:1px solid var(--line);padding:14px 24px;display:flex;flex-wrap:wrap;gap:8px 20px;align-items:baseline}
header.top h1{font-size:16px;margin:0;font-weight:600}
header.top .meta{font-size:12px;color:var(--muted);font-family:"SFMono-Regular",Consolas,"Liberation Mono",monospace}
main{max-width:1180px;margin:0 auto;padding:12px 24px 80px}
section.page{display:grid;grid-template-columns:minmax(0,.9fr) minmax(0,1.1fr);gap:28px;padding:26px 0;border-bottom:1px solid var(--line)}
section.page h2{grid-column:1/-1;font-size:12px;letter-spacing:.08em;color:var(--muted);font-weight:500;margin:0;font-family:"SFMono-Regular",Consolas,"Liberation Mono",monospace}
.orig img{width:100%;height:auto;border:1px solid var(--line);border-radius:6px;background:#fff}
.trans .blk{margin:0 0 14px}
.trans .blk.h{margin-top:22px;font-weight:600;font-size:1.06em}
.trans .blk.h:first-child{margin-top:0}
.trans .tbl{width:100%;border-collapse:collapse;margin:4px 0 12px;font-size:13.5px;line-height:1.55;background:var(--panel)}
.trans .tbl td,.trans .tbl th{border:1px solid var(--line);padding:5px 8px;vertical-align:middle;text-align:left}
.trans .tbl td.th{font-weight:600;background:var(--soft)}
.trans .tbl td.kept{color:var(--muted);text-align:right;font-variant-numeric:tabular-nums}
.trans details{margin-top:6px;font-size:12.5px;color:var(--muted)}
.trans details summary{cursor:pointer;user-select:none;color:var(--accent)}
.trans details p{margin:6px 0 0;line-height:1.7;white-space:pre-wrap}
.empty{color:var(--muted);font-size:13px}
footer{max-width:1180px;margin:0 auto;padding:24px;color:var(--muted);font-size:12px;text-align:center}
@media (max-width:860px){section.page{grid-template-columns:1fr}.orig{position:static}main{padding:8px 14px 60px}}
"""


def _html_doc(snap: dict, page_files: dict[int, str]) -> str:
    esc = html.escape
    by_page = _blocks_by_page(snap.get("blocks", []))
    stats = snap.get("stats") or {}
    title = esc(snap.get("filename", "document"))
    meta_bits = [f"目标语言：{esc(str(snap.get('target_lang', '')))}"]
    if snap.get("status"):
        meta_bits.append(f"状态：{esc(str(snap.get('status')))}")
    blocks_all = snap.get("blocks") or []
    done_n = sum(1 for b in blocks_all if b.get("dst"))
    failed_n = sum(1 for b in blocks_all if b.get("status") == "error")
    if blocks_all:
        meta_bits.append(f"已译 {done_n} 段" + (f" · 失败 {failed_n} 段" if failed_n else ""))
    if snap.get("model"):
        meta_bits.append(f"模型档位：{esc(str(snap.get('model')))}")
    if not page_files:
        meta_bits.append("轻量归档（不含页面图）")
    meta_bits.append(f"导出时间：{time.strftime('%Y-%m-%d %H:%M')}")

    parts = [
        "<!doctype html>",
        '<html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{title} · 双语对照</title>",
        f"<style>{ARCHIVE_CSS}</style></head><body>",
        '<header class="top">',
        f"<h1>{title}</h1>",
        f'<div class="meta">{" · ".join(meta_bits)}</div>',
        "</header><main>",
    ]
    for page in snap.get("pages", []):
        no = int(page.get("no", 0))
        parts.append('<section class="page">')
        parts.append(f"<h2>第 {no} 页{' · OCR' if page.get('ocr') else ''}</h2>")
        parts.append('<div class="orig">')
        img = page_files.get(no)
        if img:
            parts.append(f'<img src="{esc(img)}" alt="第 {no} 页原文" loading="lazy">')
        else:
            parts.append('<p class="empty">（本页页面图像未生成）</p>')
        parts.append("</div>")
        parts.append('<div class="trans">')
        blocks = by_page.get(no, [])
        if not blocks:
            parts.append('<p class="empty">（本页没有可翻译的文本内容）</p>')
        for b in blocks:
            if b.get("kind") == "table" and b.get("table"):
                parts.append(f'<div class="blk tbl-wrap">{_table_html(b)}')
                src = b.get("src", "")
                if src:
                    parts.append(f"<details><summary>原文</summary><p>{esc(src)}</p></details>")
                parts.append("</div>")
                continue
            cls = "blk h" if b.get("kind") == "heading" else "blk"
            dst = b.get("dst", "")
            if not dst:
                if b.get("status") == "error":
                    dst_html = f'<span class="empty">翻译失败：{esc(str(b.get("error", "")))}</span>'
                else:
                    dst_html = '<span class="empty">（未翻译）</span>'
            else:
                dst_html = esc(dst).replace("\n", "<br>")
            parts.append(f'<div class="{cls}"><div class="dst">{dst_html}</div>')
            src = b.get("src", "")
            if src:
                parts.append(f"<details><summary>原文</summary><p>{esc(src)}</p></details>")
            parts.append("</div>")
        parts.append("</div></section>")
    parts.append("</main>")
    parts.append("<footer>由 译阅 · 本地文献翻译 导出；原文件与页面图像均保存在本归档包内。</footer>")
    parts.append("</body></html>")
    return "\n".join(parts)


def build_archive(job, archives_dir: Path, include_pages: bool = True, snapshot: dict | None = None) -> Path:
    """Write data/archives/<job_id>[-lite].zip and return its path.

    include_pages=False builds a lightweight archive (bilingual HTML/Markdown + job.json
    + original.pdf, no page screenshots).
    """
    archives_dir.mkdir(parents=True, exist_ok=True)
    stem = job.id if include_pages else f"{job.id}-lite"
    snap = snapshot if snapshot is not None else job.snapshot()
    version = hashlib.sha256(json.dumps(snap, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    out = archives_dir / f"{stem}-{version}.zip"
    if out.exists():
        return out
    tmp = out.with_suffix(".zip.tmp")

    page_files: dict[int, str] = {}
    images: list[tuple[int, Path]] = []
    if include_pages:
        for page in snap.get("pages", []):
            no = int(page.get("no", 0))
            img = job.dir / f"page-{no:03d}.png"
            if img.exists():
                rel = f"pages/page-{no:03d}.png"
                page_files[no] = rel
                images.append((no, img))

    index_html = _html_doc(snap, page_files)

    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("index.html", index_html)
        zf.writestr("translation.md", _markdown(snap, bilingual=False))
        zf.writestr("bilingual.md", _markdown(snap, bilingual=True))
        zf.writestr("job.json", json.dumps(snap, ensure_ascii=False, indent=2))
        for _no, img in images:
            zf.write(img, f"pages/page-{_no:03d}.png")
        if job.pdf_path.exists():
            zf.write(job.pdf_path, "original.pdf")

    tmp.replace(out)
    return out

