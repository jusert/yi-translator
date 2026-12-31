"""PDF parsing: page rendering, text extraction with reading-order heuristics, and OCR fallback."""
from __future__ import annotations

import re
from pathlib import Path

import pymupdf

CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
SECTION_RE = re.compile(r"^\s*(?:\(?\d+(?:\.\d+)*\)?\.?\s+|\(?[IVXLC]+\)?\.\s+)[A-Z\u4e00-\u9fff]")
PAGE_NUM_RE = re.compile(r"(?i)^\s*(?:page\s*)?\d{1,4}(?:\s*(?:/|of)\s*\d{1,4})?\s*$|^\s*[ivxlcdm]{1,6}\s*$")
HAS_WORD_RE = re.compile(r"[A-Za-z\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
IDENT_RE = re.compile(r"(?i)^(?:https?://|www\.|doi\s*:?\s*10\.|10\.\d{4,9}/\S+|arxiv\s*:\s*\d|isbn[\s:=-]*[\d-]{10,}|issn[\s:=-]*\d{4}-\d{3}[\dx])")
FORMULA_RE = re.compile(r"^[A-Za-z](?:_[A-Za-z0-9]+)?\s*=|^[A-Za-z]\s*\([^)]{0,16}\)\s*$")
MATH_SYMS = set("=+−–—×÷±≤≥≈≠∑∏∫√∞∂∇^_<>|{}[]\\/~")

_ocr_engine = None
_ocr_kind = None


def _is_cjk(ch: str) -> bool:
    return bool(ch) and bool(CJK_RE.match(ch))


def _has_content(text: str) -> bool:
    return bool(HAS_WORD_RE.search(text or ""))


def _looks_like_page_number(text: str) -> bool:
    return bool(PAGE_NUM_RE.match(text.strip()))


def needs_translation(text: str) -> bool:
    """Decide whether a block/cell carries prose worth sending to the model.

    Numeric values, units/identifiers, formulas, DOI/URLs and citation-like
    fragments are kept verbatim so tables and equations survive intact.
    """
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t or _looks_like_page_number(t):
        return False
    if _is_cjk(t):
        # CJK source still needs translating into other targets, unless purely numeric.
        return True
    letters = sum(1 for ch in t if ch.isalpha())
    digits = sum(1 for ch in t if ch.isdigit())
    if letters == 0:
        return False
    if IDENT_RE.match(t) or FORMULA_RE.match(t):
        return False
    compact = t.replace(" ", "")
    math_ops = sum(1 for ch in compact if ch in MATH_SYMS)
    words = re.findall(r"[A-Za-z]+", t)
    if math_ops >= 2 and (len(words) <= 4 or math_ops >= max(2, len(words) // 2)):
        return False
    if math_ops >= 1 and letters <= 6 and digits >= 1:
        return False
    if digits >= 1:
        if letters <= 2:
            return False
        if digits > letters * 1.5 and len(words) <= 2:
            return False
    if len(compact) <= 2 and not _is_cjk(t):
        return False
    if letters <= 3 and re.fullmatch(r"[\(\[\{].{1,6}[\)\]\}]", t):
        return False
    if t.lower() in {
        "ms", "s", "kg", "g", "mg", "cm", "mm", "km", "m", "hz", "khz", "mhz",
        "gb", "mb", "kb", "tb", "ml", "l", "px", "em", "pt", "db", "fps", "rpm",
    }:
        return False
    return True


def _rect_opaque(bbox: list[float]) -> bool:
    return isinstance(bbox, (list, tuple)) and len(bbox) == 4


def _overlap_ratio(x0: float, y0: float, x1: float, y1: float, r: tuple) -> float:
    ix = max(0.0, min(x1, r[2]) - max(x0, r[0]))
    iy = max(0.0, min(y1, r[3]) - max(y0, r[1]))
    area = max(1e-6, (x1 - x0) * (y1 - y0))
    return (ix * iy) / area


def _inside_bbox(x: float, y: float, r: tuple) -> bool:
    return r[0] <= x <= r[2] and r[1] <= y <= r[3]


def _median_table_font(data: dict, bbox: tuple) -> float:
    sizes: list[tuple[float, int]] = []
    for blk in data.get("blocks", []):
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", []):
            for s in ln.get("spans", []):
                txt = str(s.get("text", "")).strip()
                if not txt:
                    continue
                sx0, sy0, sx1, sy1 = s.get("bbox", (0, 0, 0, 0))
                cx, cy = (sx0 + sx1) / 2.0, (sy0 + sy1) / 2.0
                if _inside_bbox(cx, cy, bbox):
                    sizes.append((float(s.get("size", 10.0)), max(1, len(txt))))
    if not sizes:
        return 0.0
    total = sum(w for _, w in sizes)
    acc = 0.0
    for s, w in sorted(sizes):
        acc += w
        if acc >= total / 2:
            return s
    return sizes[0][0]


def _extract_tables(
    page, data: dict | None = None, drawings: list | None = None
) -> tuple[list[dict], list[tuple]]:
    """Detect ruled tables and turn them into structured blocks (cells keep bbox + text)."""
    if drawings is None:
        try:
            drawings = page.get_drawings(extended=True)
        except Exception:
            drawings = []
    # Fast pre-check: ruled tables need several long horizontal/vertical rules; skipping
    # pages without them avoids running the expensive table finder on plain text pages.
    n_h = n_v = 0
    for d in drawings:
        if d.get("type") in ("clip", "group"):
            continue
        for it in d.get("items") or []:
            try:
                if it[0] == "l":
                    p1, p2 = it[1], it[2]
                    dx, dy = abs(p2.x - p1.x), abs(p2.y - p1.y)
                    if max(dx, dy) < 25:
                        continue
                    if dy < 4 and dx >= dy:
                        n_h += 1
                    elif dx < 4 and dy >= dx:
                        n_v += 1
                elif it[0] == "re":
                    r = it[1]
                    if max(r.width, r.height) > 25:
                        if r.width >= r.height * 4:
                            n_h += 2
                        elif r.height >= r.width * 4:
                            n_v += 2
                        else:
                            n_h += 1
                            n_v += 1
            except Exception:
                continue
    if n_h < 3 and n_v < 3:
        return [], []
    try:
        found = page.find_tables()
        tables = list(getattr(found, "tables", []) or [])
    except Exception:
        tables = []
    if not tables:
        return [], []
    if data is None:
        try:
            data = page.get_text("dict")
        except Exception:
            data = {}
    H = float(page.rect.height) or 1.0
    clamp = lambda v: max(0.0, min(1.0, v))
    blocks: list[dict] = []
    rects: list[tuple] = []
    for tab in tables:
        try:
            tb = tuple(float(v) for v in tab.bbox)
            if tb[2] - tb[0] < 4 or tb[3] - tb[1] < 4:
                continue
            extracted = tab.extract() or []
            row_objs = list(getattr(tab, "rows", []) or [])
            if not extracted or not row_objs:
                continue
            ntb = _norm_bbox(page, *tb)
            tw = max(ntb[2] - ntb[0], 1e-6)
            th = max(ntb[3] - ntb[1], 1e-6)
            cells: list[dict] = []
            rect_map: dict[tuple, dict] = {}
            for r, row_obj in enumerate(row_objs):
                row_cells = list(getattr(row_obj, "cells", None) or [])
                if not row_cells:
                    continue
                row_vals = extracted[r] if r < len(extracted) else []
                for c, rect in enumerate(row_cells):
                    if rect is None:
                        continue
                    rk = tuple(round(float(v), 1) for v in rect)
                    txt = ""
                    if c < len(row_vals) and row_vals[c] is not None:
                        txt = str(row_vals[c])
                    txt = re.sub(r"\s+", " ", txt.replace("\xad", "")).strip()
                    if rk in rect_map:
                        cell = rect_map[rk]
                        if cell["r"] == r:
                            cell["colspan"] = int(cell.get("colspan", 1)) + 1
                        else:
                            cell["rowspan"] = max(int(cell.get("rowspan", 1)), r - int(cell["r"]) + 1)
                        continue
                    nb = _norm_bbox(page, *[float(v) for v in rect])
                    rel = [
                        round(clamp((nb[0] - ntb[0]) / tw), 4),
                        round(clamp((nb[1] - ntb[1]) / th), 4),
                        round(clamp((nb[2] - ntb[0]) / tw), 4),
                        round(clamp((nb[3] - ntb[1]) / th), 4),
                    ]
                    if rel[2] - rel[0] < 0.004 or rel[3] - rel[1] < 0.004:
                        continue
                    cell = {
                        "r": r,
                        "c": c,
                        "rowspan": 1,
                        "colspan": 1,
                        "bbox": rel,
                        "src": txt,
                        "dst": "",
                        "translate": needs_translation(txt),
                        "head": r == 0,
                    }
                    rect_map[rk] = cell
                    cells.append(cell)
            if not cells:
                continue
            # Drop cells that contain only punctuation/empty and have no geometry value? Keep all for borders.
            for cell in cells:
                if not cell["src"]:
                    cell["translate"] = False
            rows_lines = []
            for r, vals in enumerate(extracted):
                vals = [re.sub(r"\s+", " ", str(v or "")).strip() for v in (vals or [])]
                if any(vals):
                    rows_lines.append(" | ".join(v for v in vals if v))
            full_text = "\n".join(rows_lines).strip()
            font_pt = _median_table_font(data, tb) or min(10.0, H * 0.013)
            blocks.append(
                {
                    "text": full_text,
                    "kind": "table",
                    "bbox": ntb,
                    "size": round(max(0.004, min(0.06, font_pt / H)), 5),
                    "translate": any(c.get("translate") for c in cells),
                    "table": {
                        "rows": int(getattr(tab, "row_count", len(extracted)) or len(extracted)),
                        "cols": int(getattr(tab, "col_count", 0) or max(len(r or []) for r in extracted)),
                        "cells": cells,
                    },
                }
            )
            rects.append(tb)
        except Exception:
            continue
    return blocks, rects


def _insert_tables(blocks: list[dict], tables: list[dict]) -> list[dict]:
    """Insert table blocks into reading order based on column overlap / vertical position."""
    if not tables:
        return blocks
    tables = sorted(tables, key=lambda b: (b["bbox"][1], b["bbox"][0]))
    for tb in tables:
        tx0, ty0, tx1, ty1 = tb["bbox"]
        idx = None
        for i, b in enumerate(blocks):
            bb = b.get("bbox")
            if not _rect_opaque(bb):
                continue
            overlap_x = min(tx1, bb[2]) - max(tx0, bb[0])
            if bb[1] >= ty0 - 0.008 and overlap_x > max(0.008, 0.15 * (tx1 - tx0)):
                idx = i
                break
        if idx is None:
            for i, b in enumerate(blocks):
                bb = b.get("bbox")
                if _rect_opaque(bb) and bb[1] >= ty1 - 0.004:
                    idx = i
                    break
        if idx is None:
            blocks.append(tb)
        else:
            blocks.insert(idx, tb)
    return blocks


def _join_lines(lines: list[str]) -> str:
    out = ""
    for raw in lines:
        ln = re.sub(r"[ \t]+", " ", raw).strip()
        if not ln:
            continue
        if not out:
            out = ln
            continue
        if re.search(r"[A-Za-z]-$", out) and ln[:1].islower():
            out = out[:-1] + ln
        elif _is_cjk(out[-1]) or _is_cjk(ln[0]):
            out += ln
        else:
            out += " " + ln
    return out.strip()


def _norm_bbox(page, x0: float, y0: float, x1: float, y1: float) -> list[float]:
    """Convert a text-space bbox to fractions [0..1] of the rendered page image."""
    W = float(page.rect.width) or 1.0
    H = float(page.rect.height) or 1.0
    if abs((page.rotation or 0) % 360) > 0.01:
        r = pymupdf.Rect(x0, y0, x1, y1) * page.rotation_matrix
        x0, y0, x1, y1 = r.x0, r.y0, r.x1, r.y1
    clamp = lambda v: round(max(0.0, min(1.0, v)), 4)
    return [clamp(x0 / W), clamp(y0 / H), clamp(x1 / W), clamp(y1 / H)]


CAPTION_RE = re.compile(
    r"(?i)^\s*(?:figure|fig\.?|table|tab\.?|chart|exhibit|scheme|algorithm|listing)\s*[A-Z]?\d"
)


def _pct(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    i = int(round(q * (len(sorted_vals) - 1)))
    return sorted_vals[max(0, min(len(sorted_vals) - 1, i))]


def _layout_bbox_from_lines(lines: list, fallback: tuple | None = None) -> tuple[float, float, float, float]:
    """Typical rectangular footprint of a block from its line boxes.

    Prose that wraps around a figure (a few unusually wide lines in an otherwise
    narrow column paragraph) gets the narrow column width instead of a huge box
    that would cover the figure/caption and cause overlay collisions.
    """
    if not lines:
        if fallback:
            return tuple(float(v) for v in fallback)  # type: ignore[return-value]
        return (0.0, 0.0, 0.0, 0.0)
    xs0 = sorted(float(l[0]) for l in lines)
    ys0 = sorted(float(l[1]) for l in lines)
    xs1 = sorted(float(l[2]) for l in lines)
    ys1 = sorted(float(l[3]) for l in lines)
    widths = sorted(max(0.0, float(l[2]) - float(l[0])) for l in lines)
    y0, y1 = ys0[0], ys1[-1]
    n = len(lines)
    med = widths[n // 2]
    wide = sum(1 for w in widths if med > 0 and w > 1.35 * med)
    if med > 0 and widths[-1] > 1.35 * med and 0 < wide <= max(1, int(0.35 * n)):
        x0 = _pct(xs0, 0.25)
        x1 = _pct(xs1, 0.75)
        if x1 - x0 < med:
            x1 = min(xs1[-1], x0 + med * 1.15)
    else:
        x0, x1 = xs0[0], xs1[-1]
    if x1 <= x0:
        x1 = x0 + max(1.0, med)
    if y1 <= y0:
        y1 = y0 + 1.0
    return (x0, y0, x1, y1)


def _figure_regions(
    page, data: dict, table_rects: list[tuple], drawings: list | None = None
) -> list[tuple[float, float, float, float]]:
    """Regions occupied by charts/diagrams/photos (not tables, not text panels).

    Vector drawings are clipped by their PDF clip paths (MuPDF reports pre-clip rects).
    Raster placements inside Form XObjects may also report oversized pre-clip bboxes, so
    an image box that covers ordinary PDF text lines is rejected; genuine photos/figures
    with no text over them are accepted and clustered with vector regions. Plain filled
    panels (shaded abstract boxes, table header bars) are filtered out afterwards.
    """
    W = float(page.rect.width) or 1.0
    H = float(page.rect.height) or 1.0
    PA = W * H
    regions: list[tuple[float, float, float, float]] = []

    def overlaps_table(box: list[float], frac: float = 0.35) -> bool:
        if not table_rects:
            return False
        ba = max(1.0, (box[2] - box[0]) * (box[3] - box[1]))
        for tr in table_rects:
            ix = max(0.0, min(box[2], tr[2]) - max(box[0], tr[0]))
            iy = max(0.0, min(box[3], tr[3]) - max(box[1], tr[1]))
            if ix * iy / ba > frac:
                return True
        return False

    text_lines: list[tuple[float, float, float, float]] = []
    for blk in data.get("blocks", []):
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", []):
            try:
                lx0, ly0, lx1, ly1 = [float(v) for v in ln["bbox"]]
            except Exception:
                continue
            if lx1 > lx0 and ly1 > ly0:
                text_lines.append((lx0, ly0, lx1, ly1))

    # Vector drawings clustered into chart/diagram regions
    boxes: list[list[float]] = []
    draw_boxes: list[tuple[float, float, float, float, str]] = []
    if drawings is None:
        try:
            drawings = page.get_drawings(extended=True)
        except Exception:
            drawings = []
    clips: list[tuple] = []
    for di, d in enumerate(drawings):
        try:
            typ = d.get("type")
            if typ == "clip":
                sc = d.get("scissor")
                if sc is not None:
                    clips.append((di, int(d.get("level", 0) or 0), sc))
                continue
            if typ == "group":
                continue
            r = d.get("rect")
            if r is None:
                continue
            x0, y0, x1, y1 = float(r.x0), float(r.y0), float(r.x1), float(r.y1)
            # Respect clip paths: MuPDF reports pre-clip rects, which can stretch far
            # beyond the visible figure (e.g. panel rules or clipped layers).
            lvl = d.get("level")
            if lvl is not None and clips:
                lv = int(lvl or 0)
                parents = [c for c in reversed(clips) if c[0] < di and c[1] < lv]
                if parents:
                    chosen = [parents[0]]
                    for c in parents[1:]:
                        if c[1] < chosen[-1][1]:
                            chosen.append(c)
                    for c in chosen:
                        sc = c[2]
                        if sc is None:
                            continue
                        x0, y0 = max(x0, float(sc.x0)), max(y0, float(sc.y0))
                        x1, y1 = min(x1, float(sc.x1)), min(y1, float(sc.y1))
            x0, y0 = max(0.0, x0), max(0.0, y0)
            x1, y1 = min(W, x1), min(H, y1)
            if x1 < x0 or y1 < y0:
                continue
            w, h = x1 - x0, y1 - y0
            if w < 0.5 and h < 0.5:
                continue
            area = max(w, 1.0) * max(h, 1.0)
            if area > 0.5 * PA:
                continue
            items = len(d.get("items") or [])
            if items <= 1 and area > 0.03 * PA:
                continue  # large plain background/panel rectangle
            if w < 2 and h < 2:
                continue
            boxes.append([x0, y0, x1, y1])
            draw_boxes.append((x0, y0, x1, y1, str(typ or "")))
        except Exception:
            continue

    # Raster image placements (photos/screenshots) that are not covered by PDF text.
    raster_boxes: list[list[float]] = []
    try:
        infos = page.get_image_info()
    except Exception:
        infos = []
    for info in infos or []:
        try:
            bb = info.get("bbox")
            if not bb or len(bb) != 4:
                continue
            x0, y0, x1, y1 = [float(v) for v in bb]
            x0, y0 = max(0.0, x0), max(0.0, y0)
            x1, y1 = min(W, x1), min(H, y1)
            w, h = x1 - x0, y1 - y0
            if w < 24 or h < 24:
                continue
            area = w * h
            if area > 0.55 * PA:
                continue
            if overlaps_table([x0, y0, x1, y1], 0.5):
                continue
            covered = 0.0
            for lx0, ly0, lx1, ly1 in text_lines:
                ix = min(x1, lx1) - max(x0, lx0)
                iy = min(y1, ly1) - max(y0, ly0)
                if ix > 0 and iy > 0:
                    covered += ix * iy
            if covered > 0.18 * area:
                continue  # oversized pre-clip bbox or background behind text
            boxes.append([x0, y0, x1, y1])
            raster_boxes.append([x0, y0, x1, y1])
        except Exception:
            continue

    clusters: list[list[float]] = []
    margin = 3.0
    for b in boxes:
        cur = [b[0] - margin, b[1] - margin, b[2] + margin, b[3] + margin]
        merged = True
        while merged:
            merged = False
            for c in clusters[:]:
                if not (cur[2] < c[0] or c[2] < cur[0] or cur[3] < c[1] or c[3] < cur[1]):
                    cur = [min(cur[0], c[0]), min(cur[1], c[1]), max(cur[2], c[2]), max(cur[3], c[3])]
                    clusters.remove(c)
                    merged = True
        clusters.append(cur)
    for c in clusters:
        w, h = c[2] - c[0], c[3] - c[1]
        ca = w * h
        if ca < 0.008 * PA or w < 25 or h < 20 or ca > 0.6 * PA:
            continue
        if overlaps_table(c):
            continue
        has_raster = any(
            c[0] <= (rb[0] + rb[2]) / 2.0 <= c[2] and c[1] <= (rb[1] + rb[3]) / 2.0 <= c[3]
            for rb in raster_boxes
        )
        inside: list[tuple[float, float, float, float, str]] = []
        for db in draw_boxes:
            cx, cy = (db[0] + db[2]) / 2.0, (db[1] + db[3]) / 2.0
            if c[0] <= cx <= c[2] and c[1] <= cy <= c[3]:
                inside.append(db)
        strokes = sum(1 for db in inside if "s" in db[4])
        # A plain filled panel behind prose / table header bar is not a figure.
        if not has_raster and strokes == 0 and len(inside) <= 2:
            fill_area = sum(max(0.0, db[2] - db[0]) * max(0.0, db[3] - db[1]) for db in inside)
            if inside and fill_area / max(1.0, ca) >= 0.45:
                continue
        if not has_raster and strokes == 0 and h < 0.05 * H and w > 0.4 * W:
            continue
        box = (max(0.0, c[0] - 5.0), max(0.0, c[1] - 5.0), min(W, c[2] + 5.0), min(H, c[3] + 5.0))
        regions.append(box)
    return regions


def _page_body_font(data: dict) -> float:
    """Weighted median font size (points) of the page's text spans."""
    sizes: list[tuple[float, int]] = []
    for blk in data.get("blocks", []):
        if blk.get("type") != 0:
            continue
        for ln in blk.get("lines", []):
            for s in ln.get("spans", []):
                txt = str(s.get("text", "")).strip()
                if txt:
                    try:
                        sizes.append((float(s.get("size", 10.0)), max(1, len(txt))))
                    except Exception:
                        continue
    if not sizes:
        return 10.0
    total = sum(w for _, w in sizes)
    acc = 0.0
    for size, w in sorted(sizes):
        acc += w
        if acc >= total / 2:
            return size
    return sizes[0][0]


def _is_figure_text(
    lines: list,
    text: str,
    regions: list[tuple],
    size: float | None = None,
    body: float | None = None,
) -> bool:
    if not regions or not lines:
        return False
    t = (text or "").strip()
    if CAPTION_RE.match(t):
        return False

    def covered(pad: float) -> int:
        n = 0
        for l in lines:
            tx0, ty0, tx1, ty1 = float(l[0]), float(l[1]), float(l[2]), float(l[3])
            area = max(1.0, (tx1 - tx0) * (ty1 - ty0))
            for r in regions:
                ix = max(0.0, min(tx1, r[2] + pad) - max(tx0, r[0] - pad))
                iy = max(0.0, min(ty1, r[3] + pad) - max(ty0, r[1] - pad))
                if ix * iy / area >= 0.5:
                    n += 1
                    break
        return n

    if covered(0.0) / len(lines) >= 0.5:
        return True
    # Short, slightly smaller labels sitting just outside a figure's vector box
    # (legend / axis / panel labels): only trust them when close, narrow and label-like.
    if size and body and size <= body * 0.93 and len(lines) <= 3 and len(t) <= 90:
        words = t.split()
        max_w = max(float(l[2]) - float(l[0]) for l in lines)
        label_like = (
            len(words) <= 6
            and max_w <= 160.0
            and not t.endswith((".", "。", ";", "；", ":", "：", ",", "，"))
        )
        if label_like and covered(16.0) / len(lines) >= 0.5:
            return True
    return False


def _resolve_overlaps(blocks: list[dict], rounds: int = 6) -> list[dict]:
    """Nudge/clip block bboxes (normalized page fractions) so no two blocks intersect."""
    eps = 0.0012
    min_h = 0.005
    min_w = 0.012

    def valid(b: dict) -> bool:
        bb = b.get("bbox")
        return isinstance(bb, list) and len(bb) == 4

    for _ in range(rounds):
        changed = False
        for i in range(len(blocks)):
            if not valid(blocks[i]):
                continue
            A = blocks[i]["bbox"]
            for j in range(i + 1, len(blocks)):
                if not valid(blocks[j]):
                    continue
                B = blocks[j]["bbox"]
                wa, ha = A[2] - A[0], A[3] - A[1]
                wb, hb = B[2] - B[0], B[3] - B[1]
                ox = min(A[2], B[2]) - max(A[0], B[0])
                oy = min(A[3], B[3]) - max(A[1], B[1])
                if ox <= eps or oy <= eps:
                    continue
                rx = ox / max(1e-6, min(wa, wb))
                ry = oy / max(1e-6, min(ha, hb))
                if ry >= rx:
                    up, dn = (A, B) if A[1] <= B[1] else (B, A)
                    hu, hd = up[3] - up[1], dn[3] - dn[1]
                    mid = (max(up[1], dn[1]) + min(up[3], dn[3])) / 2.0
                    if mid - up[1] >= min_h and dn[3] - mid >= min_h:
                        up[3] = mid - eps / 2.0
                        dn[1] = mid + eps / 2.0
                    elif up[3] + eps + min_h <= 1.0:
                        # move the lower block just below the upper one
                        dn[1] = up[3] + eps
                        dn[3] = min(1.0, dn[1] + max(min_h, hd))
                    elif dn[1] - eps - min_h >= 0.0:
                        up[3] = dn[1] - eps
                        up[1] = max(0.0, up[3] - max(min_h, hu))
                    else:
                        continue
                    changed = True
                else:
                    lf, rt = (A, B) if A[0] <= B[0] else (B, A)
                    wl, wr = lf[2] - lf[0], rt[2] - rt[0]
                    mid = (max(lf[0], rt[0]) + min(lf[2], rt[2])) / 2.0
                    if mid - lf[0] >= min_w and rt[2] - mid >= min_w:
                        lf[2] = mid - eps / 2.0
                        rt[0] = mid + eps / 2.0
                    elif lf[2] + eps + min_w <= 1.0:
                        rt[0] = lf[2] + eps
                        rt[2] = min(1.0, rt[0] + max(min_w, wr))
                    elif rt[0] - eps - min_w >= 0.0:
                        lf[2] = rt[0] - eps
                        lf[0] = max(0.0, lf[2] - max(min_w, wl))
                    else:
                        continue
                    changed = True
        if not changed:
            break
    return blocks


# ------------------------------------------------------------------ text PDFs


def _order_blocks(blocks: list[dict], page_w: float) -> list[dict]:
    """Detect two-column layouts and order blocks column-by-column."""

    def is_narrow(b: dict) -> bool:
        return (b["x1"] - b["x0"]) < 0.6 * page_w

    narrow = [b for b in blocks if is_narrow(b)]
    left = [b for b in narrow if (b["x0"] + b["x1"]) / 2 < page_w * 0.5]
    right = [b for b in narrow if (b["x0"] + b["x1"]) / 2 >= page_w * 0.5]
    if len(left) < 3 or len(right) < 3:
        return sorted(blocks, key=lambda b: (round(b["y0"] / 10.0), b["x0"]))

    ordered: list[dict] = []
    pending: list[dict] = []

    def flush() -> None:
        nonlocal pending
        if not pending:
            return
        l = [b for b in pending if (b["x0"] + b["x1"]) / 2 < page_w * 0.5]
        r = [b for b in pending if (b["x0"] + b["x1"]) / 2 >= page_w * 0.5]
        ordered.extend(sorted(l, key=lambda b: b["y0"]))
        ordered.extend(sorted(r, key=lambda b: b["y0"]))
        pending = []

    for b in sorted(blocks, key=lambda b: b["y0"]):
        if not is_narrow(b):
            flush()
            ordered.append(b)
        else:
            pending.append(b)
    flush()
    return ordered


_TERMINAL = tuple(".!?:。！？：；;…")


def _merge_fragments(blocks: list[dict], body: float) -> list[dict]:
    out: list[dict] = []
    for b in blocks:
        if out:
            p = out[-1]
            gap = b["y0"] - p["y1"]
            line_h = max(p["size"], b["size"], 1.0)
            same_size = abs(p["size"] - b["size"]) <= 0.12 * max(p["size"], 1.0)
            overlap = min(p["x1"], b["x1"]) - max(p["x0"], b["x0"])
            min_w = min(p["x1"] - p["x0"], b["x1"] - b["x0"])
            starts_lower = b["text"][:1].islower() or b["text"][:1] in ",;，；"
            ptxt = p["text"].rstrip()
            cont = (not ptxt.endswith(_TERMINAL)) or ptxt.endswith(("-", "–"))
            prominent = p["size"] > body * 1.16 and b["size"] > body * 1.16
            if (
                same_size
                and overlap > 0.5 * max(min_w, 1.0)
                and -2 <= gap <= 1.7 * line_h
                and cont
                and (starts_lower or prominent)
                and len(b["text"].split()) < 80
            ):
                if ptxt.endswith(("-", "–")):
                    p["text"] = ptxt[:-1] + b["text"]
                elif _is_cjk(ptxt[-1]) or _is_cjk(b["text"][0]):
                    p["text"] = ptxt + b["text"]
                else:
                    p["text"] = ptxt + " " + b["text"]
                p["x0"] = min(p["x0"], b["x0"])
                p["y0"] = min(p["y0"], b["y0"])
                p["x1"] = max(p["x1"], b["x1"])
                p["y1"] = max(p["y1"], b["y1"])
                p["lines"] = list(p.get("lines", [])) + list(b.get("lines", []))
                continue
        out.append(dict(b))
    return out


def _body_size(blocks: list[dict]) -> float:
    pairs = sorted((b["size"], max(1, len(b["text"]))) for b in blocks)
    total = sum(w for _, w in pairs)
    acc = 0.0
    for s, w in pairs:
        acc += w
        if acc >= total / 2:
            return s
    return 10.0


def _is_heading(b: dict, body: float) -> bool:
    t = b["text"].strip()
    if len(t) > 200:
        return False
    if b["size"] > body * 1.16 and len(t) < 140:
        return True
    if len(t) <= 90 and not t.endswith((".", "。", ";", "；")) and SECTION_RE.match(t):
        return True
    if (
        len(t) <= 40
        and len(t.split()) <= 5
        and not t.endswith((".", "。", ",", "，", ":", "：", ";", "；"))
        and (t[:1].isupper() or _is_cjk(t[:1]))
    ):
        return True
    return False


def extract_text_blocks(page, include_tables: bool = True, return_figures: bool = False):
    W, H = page.rect.width, page.rect.height
    data = page.get_text("dict")
    try:
        drawings = page.get_drawings(extended=True)
    except Exception:
        try:
            drawings = page.get_drawings()
        except Exception:
            drawings = []
    table_blocks: list[dict] = []
    table_rects: list[tuple] = []
    if include_tables:
        table_blocks, table_rects = _extract_tables(page, data, drawings)
    fig_regions = _figure_regions(page, data, table_rects, drawings) if include_tables else []
    body_font = _page_body_font(data)
    raw: list[dict] = []
    for b in data.get("blocks", []):
        if b.get("type") != 0:
            continue
        lines: list[str] = []
        line_boxes: list[tuple] = []
        sizes: list[tuple[float, int]] = []
        x0 = y0 = 1e9
        x1 = y1 = -1e9
        for ln in b.get("lines", []):
            spans = [s for s in ln.get("spans", []) if str(s.get("text", "")).strip()]
            if not spans:
                continue
            t = "".join(str(s["text"]) for s in ln["spans"])
            if not t.strip():
                continue
            lines.append(t)
            for s in spans:
                sizes.append((float(s.get("size", 10.0)), max(1, len(str(s["text"]).strip()))))
            lx0, ly0, lx1, ly1 = [float(v) for v in ln["bbox"]]
            line_boxes.append((lx0, ly0, lx1, ly1))
            x0, y0 = min(x0, lx0), min(y0, ly0)
            x1, y1 = max(x1, lx1), max(y1, ly1)
        if not lines:
            continue
        if table_rects:
            skip = False
            cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
            for tr in table_rects:
                if _inside_bbox(cx, cy, tr) or _overlap_ratio(x0, y0, x1, y1, tr) > 0.25:
                    skip = True
                    break
            if skip:
                continue
        text = _join_lines(lines)
        # Keep number/symbol-only lines too: they are not translated, but preserve layout.
        if not _has_content(text) and not re.search(r"\d", text):
            continue
        total_w = sum(w for _, w in sizes) or 1
        size = sum(s * w for s, w in sizes) / total_w
        # Text inside figures/charts/diagrams is not translated (avoids overlay collisions).
        if fig_regions and _is_figure_text(line_boxes, text, fig_regions, size, body_font):
            continue
        # Strip short running headers / footers (but keep first-page titles which sit lower)
        if (y1 < H * 0.04 or y0 > H * 0.962) and len(text) < 100:
            continue
        raw.append(
            {
                "text": text,
                "x0": x0,
                "y0": y0,
                "x1": x1,
                "y1": y1,
                "size": size,
                "lines": line_boxes,
            }
        )

    if not raw:
        out_blocks = _resolve_overlaps(table_blocks)
        return (out_blocks, fig_regions) if return_figures else out_blocks
    ordered = _order_blocks(raw, W)
    body = _body_size(ordered)
    merged = _merge_fragments(ordered, body)
    blocks: list[dict] = []
    for m in merged:
        txt = m["text"].strip()
        if not txt:
            continue
        # Only treat bare numbers as page numbers near the page edges; in-body numbers
        # (axis ticks, sample sizes, etc.) are kept as untranslated blocks for layout.
        near_edge = m["y1"] < H * 0.08 or m["y0"] > H * 0.92
        if _looks_like_page_number(txt) and near_edge:
            continue
        if not _has_content(txt) and len(txt) < 2:
            continue
        lx0, ly0, lx1, ly1 = _layout_bbox_from_lines(
            m.get("lines") or [], fallback=(m["x0"], m["y0"], m["x1"], m["y1"])
        )
        blocks.append(
            {
                "text": txt,
                "kind": "heading" if _is_heading(m, body) else "text",
                "bbox": _norm_bbox(page, lx0, ly0, lx1, ly1),
                "size": round(max(0.004, min(0.08, float(m["size"]) / (H or 1.0))), 5),
                "translate": needs_translation(txt),
            }
        )
    if table_blocks:
        blocks = _insert_tables(blocks, table_blocks)
    out_blocks = _resolve_overlaps(blocks)
    return (out_blocks, fig_regions) if return_figures else out_blocks


# ------------------------------------------------------------------------- OCR


def _get_ocr():
    global _ocr_engine, _ocr_kind
    if _ocr_engine is None:
        try:
            from rapidocr import RapidOCR  # newer package, PP-OCRv6 models

            from yi.infra.paths import FROZEN
            if FROZEN:
                import rapidocr
                models = Path(rapidocr.__file__).resolve().parent / 'models'
                names = {'Det.model_path': 'PP-OCRv6_det_small.onnx',
                         'Rec.model_path': 'PP-OCRv6_rec_small.onnx',
                         'Cls.model_path': 'ch_ppocr_mobile_v2.0_cls_mobile.onnx'}
                for name in names.values():
                    if not (models / name).is_file():
                        raise RuntimeError('发行包缺少 OCR 模型: ' + name)
                _ocr_engine = RapidOCR(params={key: str(models / name) for key, name in names.items()})
            else:
                _ocr_engine = RapidOCR()
            _ocr_kind = "rapidocr"
        except ImportError:
            from rapidocr_onnxruntime import RapidOCR

            _ocr_engine = RapidOCR()
            _ocr_kind = "rapidocr_onnxruntime"
    return _ocr_engine


def _group_ocr_lines(lines: list[dict], page_w: float) -> list[dict]:
    mid = page_w / 2.0
    spans = [l for l in lines if l["x0"] < mid - 0.04 * page_w and l["x1"] > mid + 0.04 * page_w]
    left = [l for l in lines if (l["x0"] + l["x1"]) / 2 < mid]
    right = [l for l in lines if (l["x0"] + l["x1"]) / 2 >= mid]

    def yc(l: dict) -> float:
        return (l["y0"] + l["y1"]) / 2.0

    if not spans and len(left) >= 3 and len(right) >= 3:
        seq = [("L", l) for l in sorted(left, key=yc)] + [("R", l) for l in sorted(right, key=yc)]
    else:
        seq = [("S", l) for l in sorted(lines, key=lambda l: (round(yc(l) / 4.0), l["x0"]))]

    hs = sorted(max(1.0, l["y1"] - l["y0"]) for l in lines)
    med_h = hs[len(hs) // 2] if hs else 12.0
    paras: list[tuple[list[dict], list[str]]] = []
    cur: list[dict] = []
    prev: dict | None = None
    prev_col: str | None = None
    for col, l in seq:
        new_para = True
        if prev is not None:
            gap = l["y0"] - prev["y1"]
            column_shift = prev["x1"] <= mid + 0.02 * page_w and l["x0"] >= mid - 0.02 * page_w
            new_para = (
                col != prev_col
                or gap > max(5.0, med_h * 0.45)
                or column_shift
                or (prev["y1"] - l["y1"] > med_h * 0.8)
            )
        if new_para and cur:
            paras.append((cur, [x["text"] for x in cur]))
            cur = []
        cur.append(l)
        prev, prev_col = l, col
    if cur:
        paras.append((cur, [x["text"] for x in cur]))

    out: list[dict] = []
    for group, texts in paras:
        heights = [max(1.0, x["y1"] - x["y0"]) for x in group]
        size = sum(heights) / len(heights)
        joined = _join_lines(texts)
        if not joined:
            continue
        kind = "text"
        no_terminal = not joined.rstrip().endswith((".", "。", "，", ",", ";", "；"))
        if (
            len(joined) < 90
            and no_terminal
            and (
                SECTION_RE.match(joined)
                or (len(group) == 1 and len(joined) <= 40)
                or size > med_h * 1.08
            )
        ):
            kind = "heading"
        bx0 = min(float(x["x0"]) for x in group)
        by0 = min(float(x["y0"]) for x in group)
        bx1 = max(float(x["x1"]) for x in group)
        by1 = max(float(x["y1"]) for x in group)
        lx0, ly0, lx1, ly1 = _layout_bbox_from_lines(
            [(float(x["x0"]), float(x["y0"]), float(x["x1"]), float(x["y1"])) for x in group],
            fallback=(bx0, by0, bx1, by1),
        )
        med_line_h = sorted(heights)[len(heights) // 2]
        out.append({"text": joined, "kind": kind, "bbox_px": (lx0, ly0, lx1, ly1), "size_px": med_line_h})
    return out


def _dedupe_ocr_lines(lines: list[dict]) -> list[dict]:
    """Drop duplicate/overlapping OCR detections (keeps the higher-confidence/longer text)."""
    def norm(s: str) -> str:
        return re.sub(r"\s+", "", s or "")

    ranked = sorted(
        lines,
        key=lambda l: (
            -float(l.get("conf", 0.0)),
            -len(norm(l.get("text", ""))),
            -max(0.0, (l["x1"] - l["x0"]) * (l["y1"] - l["y0"])),
        ),
    )
    kept: list[dict] = []
    for l in ranked:
        la = max(1.0, (l["x1"] - l["x0"]) * (l["y1"] - l["y0"]))
        lt = norm(l.get("text", ""))
        dup = False
        for k in kept:
            ix = max(0.0, min(l["x1"], k["x1"]) - max(l["x0"], k["x0"]))
            iy = max(0.0, min(l["y1"], k["y1"]) - max(l["y0"], k["y0"]))
            if ix <= 0 or iy <= 0:
                continue
            ka = max(1.0, (k["x1"] - k["x0"]) * (k["y1"] - k["y0"]))
            ratio = (ix * iy) / max(1.0, min(la, ka))
            if ratio < 0.55:
                continue
            kt = norm(k.get("text", ""))
            same_text = bool(lt and kt and (lt == kt or lt in kt or kt in lt))
            if same_text or ratio >= 0.8:
                dup = True
                break
        if not dup:
            kept.append(l)
    return kept


def ocr_page_blocks(image_path: str, page_w: int, page_h: int | None = None) -> list[dict]:
    items: list[tuple] = []
    try:
        engine = _get_ocr()
        raw = engine(image_path)
        if _ocr_kind == "rapidocr" and raw is not None:
            boxes = getattr(raw, "boxes", None)
            txts = getattr(raw, "txts", None) or []
            scores = getattr(raw, "scores", None) or []
            if boxes is not None:
                items = list(zip(boxes, txts, scores))
        else:
            result, _ = raw
            items = list(result or [])
    except Exception as error:
        raise RuntimeError(f"OCR 处理失败: {error}") from error
    lines: list[dict] = []
    for item in items:
        try:
            box, text, conf = item
            text = str(text).strip()
            if float(conf) < 0.45 or not text:
                continue
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            lines.append(
                {
                    "text": text,
                    "conf": float(conf),
                    "x0": min(xs),
                    "x1": max(xs),
                    "y0": min(ys),
                    "y1": max(ys),
                }
            )
        except Exception:
            continue
    if not lines:
        return []
    lines = _dedupe_ocr_lines(lines)
    blocks = _group_ocr_lines(lines, float(page_w))
    pw = float(page_w) or 1.0
    ph = float(page_h or page_w) or 1.0
    clamp = lambda v: round(max(0.0, min(1.0, v)), 4)
    cleaned = []
    for b in blocks:
        t = b["text"].strip()
        if not t:
            continue
        bx0, by0, bx1, by1 = b["bbox_px"]
        if _looks_like_page_number(t) and (by1 < ph * 0.08 or by0 > ph * 0.92):
            continue
        line_h = float(b.get("size_px") or max(1.0, by1 - by0))
        cleaned.append(
            {
                "text": t,
                "kind": b["kind"],
                "bbox": [clamp(bx0 / pw), clamp(by0 / ph), clamp(bx1 / pw), clamp(by1 / ph)],
                "size": round(max(0.004, min(0.08, (line_h / ph) * 0.82)), 5),
                "translate": needs_translation(t),
            }
        )
    return _resolve_overlaps(cleaned)


# ------------------------------------------------------------------- page entry


def parse_page(doc, index: int, out_dir: Path, zoom: float = 1.8) -> tuple[dict, list[dict]]:
    """Render one PDF page to PNG and extract translatable blocks (OCR fallback for scans)."""
    page = doc[index]
    no = index + 1
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    png_path = out_dir / f"page-{no:03d}.png"
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
    pix.save(str(png_path))
    width, height = pix.width, pix.height

    blocks, fig_regions = extract_text_blocks(page, return_figures=True)
    total_chars = sum(len(b["text"]) for b in blocks)
    is_ocr = False
    if total_chars < 30:
        ocr_blocks = ocr_page_blocks(str(png_path), width, height)
        if sum(len(b["text"]) for b in ocr_blocks) > total_chars:
            blocks = ocr_blocks
            is_ocr = True
    figures: list[list[float]] = []
    if not is_ocr and fig_regions:
        for r in fig_regions:
            nb = _norm_bbox(page, r[0], r[1], r[2], r[3])
            if nb[2] - nb[0] >= 0.01 and nb[3] - nb[1] >= 0.01:
                figures.append(nb)
    return {"ocr": is_ocr, "width": width, "height": height, "figures": figures}, blocks


# ------------------------------------------------------------- text utilities

_SENT_BOUND = re.compile(r"(?<=[.!?。！？；;])(?=\s|[A-Za-z\u4e00-\u9fff])")


def _smart_join(a: str, b: str) -> str:
    if not a:
        return b
    if _is_cjk(a[-1]) or _is_cjk(b[0]):
        return a + b
    return a + " " + b


def split_chunks(text: str, max_len: int = 650) -> list[str]:
    """Split long paragraphs at sentence boundaries so each chunk fits the model comfortably."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_len:
        return [text]
    units = [u.strip() for u in _SENT_BOUND.split(text) if u.strip()]
    chunks: list[str] = []
    cur = ""
    for u in units:
        if len(u) > max_len:
            if cur:
                chunks.append(cur)
                cur = ""
            words = u.split(" ")
            buf = ""
            for w in words:
                if len(w) > max_len:
                    if buf:
                        chunks.append(buf)
                        buf = ""
                    for k in range(0, len(w), max_len):
                        chunks.append(w[k : k + max_len])
                    continue
                cand = _smart_join(buf, w) if buf else w
                if len(cand) > max_len:
                    chunks.append(buf)
                    buf = w
                else:
                    buf = cand
            if buf:
                cur = buf
            continue
        cand = _smart_join(cur, u)
        if len(cand) > max_len:
            chunks.append(cur)
            cur = u
        else:
            cur = cand
    if cur:
        chunks.append(cur)
    return [c.strip() for c in chunks if c.strip()]

