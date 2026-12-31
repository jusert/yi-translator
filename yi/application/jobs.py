"""Job orchestration: parse first (OCR/text), wait for model confirmation, then translate.

Lifecycle:
  parsing -> parsed           (upload only parses in the background; no LLM work yet)
  parsed  -> queued -> processing -> done / error / paused / interrupted
  any resting state -> retranslate_all(model) -> queued -> processing -> done
"""
from __future__ import annotations

import asyncio
import collections
import copy
import difflib
import json
import os
import re
import shutil
import time
import uuid
from types import SimpleNamespace

from core.parse_runtime import ParseRuntime
from core.pipeline import Pipeline, PipelineContext, Sink
from yi.infra.storage import SnapshotWriter
from pathlib import Path

import pymupdf

from yi.domain import docparse, llm
from core import (
    DispatchPolicy,
    Glossary as CoreGlossary,
    KernelRuntime,
    LlmBackend,
    LlmCache,
)


class _CoreErrorTypes:
    """把 llm 的错误类型桥接给内核，保证重试分类与重构前完全一致。"""

    Truncated = llm.LLMTruncatedError
    Transient = llm.LLMTransientError
    Permanent = llm.LLMError

BASE = Path(__file__).resolve().parent
DATA = llm.DATA
JOBS_DIR = DATA / "jobs"
UPLOADS = DATA / "uploads"
ARCHIVES = DATA / "archives"
JOBS_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS.mkdir(parents=True, exist_ok=True)
ARCHIVES.mkdir(parents=True, exist_ok=True)

# Structural events are persisted immediately; per-block events are throttled.
PERSIST_EVENTS = {"job", "page", "page_error", "job_done", "job_error"}
PERSIST_DELAY_EVENTS = {"start", "done", "fail", "cell"}
HISTORY_EVENTS = PERSIST_EVENTS | PERSIST_DELAY_EVENTS
HISTORY_MAX = 4000
SUB_QUEUE_MAX = 1000
PERSIST_THROTTLE = 1.5
SNAPSHOTS = SnapshotWriter()
TRANSIENT_RETRIES = 2
ACTIVE_STATUSES = ("queued", "processing")
PARSING_STATUS = "parsing"
PARSED_STATUS = "parsed"
# Bump when page parsing / layout geometry changes; old jobs are re-aligned once on load.
LAYOUT_REV = 3


class JobActionError(Exception):
    """User-facing action failure with an HTTP status code."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _block_totals(job: "Job") -> tuple[int, int]:
    blocks = [b for b in job.blocks.values() if not b.get("hidden")]
    total = len(blocks)
    finished = sum(1 for b in blocks if b.get("status") in ("done", "error"))
    return total, finished


def _can_resume(job: "Job") -> bool:
    if job.status in ACTIVE_STATUSES or job.status in ("deleted", PARSING_STATUS, PARSED_STATUS):
        return False
    if any(b.get("status") == "pending" and not b.get("hidden") for b in job.blocks.values()):
        return True
    if job.status in ("paused", "interrupted"):
        return True
    if job.status in ("error", "done"):
        if job.page_count == 0:
            return True
        return len(job.pages) < job.page_count
    return False


def _bid_index(bid: str) -> int:
    m = re.search(r"b(\d+)$", str(bid or ""))
    return int(m.group(1)) if m else 10**6


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def _text_sim(a: str, b: str) -> float:
    """Similarity of two already-normalized block texts (cheap prefilter + difflib)."""
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    if not la or not lb:
        return 0.0
    lo, hi = (la, lb) if la <= lb else (lb, la)
    if lo >= 8 and (a in b or b in a):
        return 0.99 * lo / hi
    if hi > 2.6 * lo:
        return 0.0
    return difflib.SequenceMatcher(None, a[:600], b[:600], autojunk=False).ratio()


def _bbox_overlap_frac(bb, box) -> float:
    try:
        ix = max(0.0, min(float(bb[2]), float(box[2])) - max(float(bb[0]), float(box[0])))
        iy = max(0.0, min(float(bb[3]), float(box[3])) - max(float(bb[1]), float(box[1])))
        area = max(1e-9, (float(bb[2]) - float(bb[0])) * (float(bb[3]) - float(bb[1])))
        return ix * iy / area
    except Exception:
        return 0.0


def _center_inside(bb, box) -> bool:
    try:
        cx = (float(bb[0]) + float(bb[2])) / 2.0
        cy = (float(bb[1]) + float(bb[3])) / 2.0
        return float(box[0]) <= cx <= float(box[2]) and float(box[1]) <= cy <= float(box[3])
    except Exception:
        return False


def _migrate_job_layout(
    job: "Job",
) -> tuple[dict[str, dict], dict[int, list[list[float]]]] | None:
    """One-time layout realignment for jobs parsed before figure filtering / de-overlap.

    Works on a deep copy and returns (new block mapping, figures per page), or None if
    the PDF is gone. Existing translations are kept, matched block geometry is refreshed
    from a fresh parse, figure-internal blocks are hidden, and leftover intersections
    are resolved.
    """
    if not job.pdf_path.exists():
        return None
    try:
        doc = pymupdf.open(str(job.pdf_path))
    except Exception:
        return None
    blocks = {bid: copy.deepcopy(b) for bid, b in job.blocks.items()}
    figs_by_page: dict[int, list[list[float]]] = {}
    try:
        by_page: dict[int, list[dict]] = {}
        for b in blocks.values():
            try:
                by_page.setdefault(int(b.get("page", 0)), []).append(b)
            except Exception:
                continue
        for no in sorted(job.pages):
            meta = job.pages.get(no) or {}
            idx = int(no) - 1
            old = sorted(by_page.get(int(no), []), key=lambda b: _bid_index(b.get("id", "")))
            figures: list[list[float]] = []
            figs: list[tuple] = []
            tbl_boxes: list = []
            if meta.get("ocr"):
                img = job.dir / f"page-{int(no):03d}.png"
                w, h = int(meta.get("width") or 0), int(meta.get("height") or 0)
                if not img.exists() or not w or not h:
                    if not old:
                        continue
                    new = docparse.ocr_page_blocks(str(img), w, h) if img.exists() and w and h else []
                else:
                    new = docparse.ocr_page_blocks(str(img), w, h)
                figs_by_page[int(no)] = []
            else:
                if idx < 0 or idx >= doc.page_count:
                    continue
                page = doc[idx]
                parsed = docparse.extract_text_blocks(page, return_figures=True)
                new, figs = parsed
                for r in figs:
                    nb = docparse._norm_bbox(page, r[0], r[1], r[2], r[3])
                    if nb[2] - nb[0] >= 0.01 and nb[3] - nb[1] >= 0.01:
                        figures.append(nb)
                figs_by_page[int(no)] = figures
            if not old:
                continue
            new_text = [nb for nb in new if nb.get("kind") != "table" and nb.get("text")]
            tbl_boxes = [nb["bbox"] for nb in new if nb.get("kind") == "table" and len(nb.get("bbox") or []) == 4]
            new_boxes = [nb["bbox"] for nb in new if len(nb.get("bbox") or []) == 4]
            new_norm = [_norm_text(nb.get("text", "")) for nb in new_text]
            old_norm = [_norm_text(ob.get("src", "")) for ob in old]
            old_exact: dict[str, list[int]] = {}
            for j, t in enumerate(old_norm):
                if t:
                    old_exact.setdefault(t, []).append(j)
            is_ocr = bool(meta.get("ocr"))
            W = float(meta.get("width") or 1) if is_ocr else (float(doc[idx].rect.width) or 1.0)
            H = float(meta.get("height") or 1) if is_ocr else (float(doc[idx].rect.height) or 1.0)
            matched: set[int] = set()
            fresh_match: list[int | None] = [None] * len(new_text)
            cursor = 0
            # Align fresh blocks to old blocks (old may contain extra figure text blocks).
            for k, nb in enumerate(new_text):
                nt = new_norm[k]
                if not nt:
                    continue
                j_best, s_best = -1, 0.0
                for j in old_exact.get(nt, ()):
                    if j >= cursor and j not in matched:
                        j_best, s_best = j, 1.0
                        break
                if j_best < 0 and len(nt) >= 4:
                    stop = min(len(old), cursor + 80)
                    for j in range(cursor, stop):
                        if j in matched:
                            continue
                        sc = _text_sim(nt, old_norm[j])
                        if sc > s_best:
                            s_best, j_best = sc, j
                        if sc >= 0.95:
                            break
                if j_best < 0 or s_best < 0.72:
                    continue
                matched.add(j_best)
                fresh_match[k] = j_best
                cursor = j_best + 1
                ob = old[j_best]
                ob.pop("hidden", None)
                nb_bbox = nb.get("bbox")
                if isinstance(nb_bbox, (list, tuple)) and len(nb_bbox) == 4:
                    ob["bbox"] = [float(v) for v in nb_bbox]
                if nb.get("size") is not None:
                    ob["size"] = nb["size"]
                tr = nb.get("translate", True) is not False
                ob["translate"] = tr
                if not tr:
                    if ob.get("status") == "done":
                        ob["dst"] = ob.get("src", "")
                        ob["kept"] = True
                else:
                    ob.pop("kept", None)
            # Old blocks with no fresh counterpart: table cells stay; figure/duplicate text hides.
            for j, ob in enumerate(old):
                if j in matched:
                    continue
                bb = ob.get("bbox")
                if not (isinstance(bb, (list, tuple)) and len(bb) == 4):
                    continue
                if tbl_boxes and any(_center_inside(bb, tbox) for tbox in tbl_boxes):
                    continue
                if new_boxes and any(_bbox_overlap_frac(bb, nbox) >= 0.55 for nbox in new_boxes):
                    ob["hidden"] = True
                    continue
                if figs:
                    pt = (float(bb[0]) * W, float(bb[1]) * H, float(bb[2]) * W, float(bb[3]) * H)
                    src = ob.get("src", "")
                    label_like = len(src) <= 90 and len(src.split()) <= 6
                    pad = 16.0 if label_like else 4.0
                    for r in figs:
                        exp = (r[0] - pad, r[1] - pad, r[2] + pad, r[3] + pad)
                        if _bbox_overlap_frac(pt, exp) >= 0.5:
                            ob["hidden"] = True
                            break
            # Restore long fresh paragraphs that an earlier migration wrongly dropped
            # (e.g. prose inside a shaded callout panel mistaken for figure text).
            added: list[dict] = []
            old_boxes = [ob["bbox"] for ob in old if isinstance(ob.get("bbox"), (list, tuple)) and len(ob["bbox"]) == 4]
            existing_ids = set(blocks.keys())
            page_max_b = 0
            for ob in old:
                page_max_b = max(page_max_b, _bid_index(ob.get("id", "")))
            for k, nb in enumerate(new_text):
                if fresh_match[k] is not None:
                    continue
                if len(nb.get("text", "")) < 80:
                    continue
                nbb = nb.get("bbox")
                if not (isinstance(nbb, (list, tuple)) and len(nbb) == 4):
                    continue
                if any(_bbox_overlap_frac(nbb, obb) >= 0.25 for obb in old_boxes):
                    continue
                prev_num = 0
                for kk in range(k - 1, -1, -1):
                    if fresh_match[kk] is not None:
                        prev_num = _bid_index(old[fresh_match[kk]].get("id", ""))
                        break
                next_num = None
                for kk in range(k + 1, len(new_text)):
                    if fresh_match[kk] is not None:
                        next_num = _bid_index(old[fresh_match[kk]].get("id", ""))
                        break
                chosen = 0
                if next_num is not None and next_num > prev_num + 1:
                    for cand in range(prev_num + 1, next_num):
                        bid = f"p{int(no)}b{cand}"
                        if bid not in existing_ids:
                            chosen = cand
                            break
                if not chosen:
                    chosen = max(page_max_b, 0) + 1
                    while f"p{int(no)}b{chosen}" in existing_ids:
                        chosen += 1
                bid = f"p{int(no)}b{chosen}"
                page_max_b = max(page_max_b, chosen)
                entry = {
                    "id": bid,
                    "page": int(no),
                    "src": nb["text"],
                    "kind": nb.get("kind", "text"),
                    "bbox": [float(v) for v in nbb],
                    "size": nb.get("size"),
                    "translate": bool(nb.get("translate", True)),
                    "status": "pending",
                    "dst": "",
                    "cached": False,
                    "error": "",
                }
                blocks[bid] = entry
                existing_ids.add(bid)
                added.append(entry)
            visible = [
                b for b in old + added
                if not b.get("hidden") and isinstance(b.get("bbox"), (list, tuple)) and len(b["bbox"]) == 4
            ]
            if visible:
                docparse._resolve_overlaps(visible)
    finally:
        try:
            doc.close()
        except Exception:
            pass
    ordered = sorted(
        blocks.items(),
        key=lambda kv: (int(kv[1].get("page") or 0), _bid_index(kv[0]), kv[0]),
    )
    return dict(ordered), figs_by_page


def _compute_layout_bboxes(job: "Job") -> dict[str, list[float]]:
    """Re-derive normalized bboxes for old jobs whose blocks predate layout metadata."""
    out: dict[str, list[float]] = {}
    if not job.pdf_path.exists():
        return out
    try:
        doc = pymupdf.open(str(job.pdf_path))
    except Exception:
        return out
    try:
        by_page: dict[int, list[dict]] = {}
        for b in job.blocks.values():
            if isinstance(b.get("bbox"), (list, tuple)) and len(b["bbox"]) == 4:
                continue
            try:
                no = int(b.get("page"))
            except Exception:
                continue
            by_page.setdefault(no, []).append(b)
        for no, blks in by_page.items():
            idx = no - 1
            if idx < 0 or idx >= doc.page_count:
                continue
            page = doc[idx]
            meta = job.pages.get(no) or {}
            if meta.get("ocr"):
                img = job.dir / f"page-{no:03d}.png"
                w, h = int(meta.get("width") or 0), int(meta.get("height") or 0)
                if not w or not h or not img.exists():
                    continue
                raw = docparse.ocr_page_blocks(str(img), w, h)
            else:
                raw = docparse.extract_text_blocks(page, include_tables=False)
            if not raw:
                continue
            blks.sort(key=lambda b: _bid_index(b.get("id", "")))
            for k, blk in enumerate(blks):
                if k < len(raw) and raw[k].get("bbox"):
                    out[blk["id"]] = raw[k]["bbox"]
    finally:
        doc.close()
    return out


class Job:
    def __init__(
        self,
        job_id: str,
        filename: str,
        target_lang: str,
        created_at: float,
        model: str | None = None,
    ):
        self.id = job_id
        self.filename = filename
        self.target_lang = target_lang
        self.created_at = created_at
        self.model = model or llm.active_mode()
        # parsing | parsed | queued | processing | paused | done | error | interrupted | deleted
        self.status = PARSING_STATUS
        self.error: str | None = None
        self.page_count = 0
        self.pages: dict[int, dict] = {}
        self.blocks: dict[str, dict] = {}
        self.stats: dict = {}
        self.seq = 0
        self.force_retranslate = False
        self.translation_context = None
        self.layout_rev = LAYOUT_REV
        self.history: collections.deque = collections.deque(maxlen=HISTORY_MAX)
        self.subs: set[asyncio.Queue] = set()
        self.task: asyncio.Task | None = None
        self._persist_timer = None
        self._dirty = False
        self._last_persist = 0.0
        self._logged_status: str | None = None

        self.pdf_path: Path = UPLOADS / f"{job_id}.pdf"
        self.dir: Path = JOBS_DIR / job_id

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "filename": self.filename,
            "target_lang": self.target_lang,
            "created_at": self.created_at,
            "model": self.model,
            "force_retranslate": bool(self.force_retranslate),
            "translation_context": self.translation_context,
            "status": self.status,
            "error": self.error,
            "page_count": self.page_count,
            "stats": self.stats,
            "seq": self.seq,
            "layout_rev": self.layout_rev,
            "pages": [self.pages[k] for k in sorted(self.pages)],
            "blocks": [b for b in self.blocks.values() if not b.get("hidden")],
            "can_resume": _can_resume(self),
        }

    def _persist(self) -> None:
        # Detach mutable dictionaries on the event loop before the writer sees them.
        snapshot = copy.deepcopy(self.snapshot())
        SNAPSHOTS.submit(self.dir / "job.json", snapshot)
        self._last_persist = time.time()
        self._dirty = False

    def _flush_persist_now(self) -> None:
        if self._persist_timer is not None:
            try:
                self._persist_timer.cancel()
            except Exception:
                pass
            self._persist_timer = None
        self._dirty = False
        self._persist()

    def _schedule_persist(self) -> None:
        self._dirty = True
        if self._persist_timer is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._flush_persist_now()
            return
        delay = max(0.15, PERSIST_THROTTLE - (time.time() - self._last_persist))
        self._persist_timer = loop.call_later(delay, self._persist_tick)

    def _persist_tick(self) -> None:
        self._persist_timer = None
        if self._dirty:
            self._flush_persist_now()

    def emit(self, type_: str, **payload) -> dict:
        self.seq += 1
        ev = {"seq": self.seq, "type": type_, **payload}
        # Deltas are stream-only: never kept in history (snapshot + done events restore state).
        if type_ != "delta":
            self.history.append(ev)
        for q in list(self.subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                # Slow client: drop it so it reconnects with a fresh snapshot instead of buffering.
                self.subs.discard(q)
                try:
                    q.get_nowait()
                except Exception:
                    pass
                try:
                    q.put_nowait(None)
                except Exception:
                    pass
        if type_ in PERSIST_EVENTS:
            self._flush_persist_now()
        elif type_ in PERSIST_DELAY_EVENTS:
            self._schedule_persist()
        return ev


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.tasks: set[asyncio.Task] = set()
        # 共享并发资源核心：闸门/调度器/后端/缓存/术语表都来自同一个 runtime，
        # Web 层与任何离线调用方只要持有它，就共享同一套并发上限与预热状态。
        self.runtime = KernelRuntime(
            LlmBackend(),
            CoreGlossary(),
            LlmCache(),
            error_types=_CoreErrorTypes,
            max_concurrent_docs=llm.PARALLEL,
            max_inflight_requests=llm.MAX_INFLIGHT_REQUESTS,
            policy=DispatchPolicy(concurrency=llm.IN_JOB),
        )
        self.workers = self.runtime.gate        # 多文件并发闸门（async with 语义兼容）
        self.scheduler = self.runtime.scheduler  # 块级翻译调度器
        self.parse_sem = asyncio.Semaphore(llm.PARSE_WORKERS)
        self.parser = ParseRuntime(llm.PARSE_WORKERS, cache_dir=DATA / "parse-cache")
        self._model_lock = asyncio.Lock()
        self._migrate_locks: dict[str, asyncio.Lock] = {}
        self._load_existing()

    def _load_existing(self) -> None:
        for jf in sorted(JOBS_DIR.glob("*/job.json")):
            try:
                data = json.loads(jf.read_text(encoding="utf-8"))
            except Exception:
                continue
            status = data.get("status", "done")
            error = data.get("error")
            if status in ("queued", "processing"):
                status = "interrupted"
                error = "服务重启，任务已中断。点击「继续」或重新上传同一文件即可复用缓存继续。"
            job = Job(
                data["id"],
                data.get("filename", "document.pdf"),
                data.get("target_lang", "zh"),
                float(data.get("created_at", time.time())),
                data.get("model") or "fast",
            )
            job.page_count = int(data.get("page_count", 0))
            job.status = status
            job.error = error
            job.seq = int(data.get("seq", 0))
            job.layout_rev = int(data.get("layout_rev", 0))
            job.stats = data.get("stats") or {}
            job.force_retranslate = bool(data.get("force_retranslate", False))
            job.translation_context = data.get("translation_context")
            for p in data.get("pages", []):
                job.pages[int(p["no"])] = p
            for b in data.get("blocks", []):
                if b.get("status") in ("pending", "streaming"):
                    b.update(status="pending", dst="", cached=False, error="")
                job.blocks[b["id"]] = b
            if status == PARSING_STATUS and job.page_count > 0 and len(job.pages) >= job.page_count:
                job.status = PARSED_STATUS
            self.jobs[job.id] = job

    # ------------------------------------------------------------ worker mgmt

    def summary(self) -> dict:
        s = {
            "parallel": llm.PARALLEL,
            "in_job": llm.IN_JOB,
            "running": 0,
            "queued": 0,
            "paused": 0,
            "parsing": 0,
            "parsed": 0,
        }
        for j in self.jobs.values():
            if j.status == "processing":
                s["running"] += 1
            elif j.status == "queued":
                s["queued"] += 1
            elif j.status == "paused":
                s["paused"] += 1
            elif j.status == PARSING_STATUS:
                s["parsing"] += 1
            elif j.status == PARSED_STATUS:
                s["parsed"] += 1
        return s

    def active_count(self) -> int:
        return sum(1 for j in self.jobs.values() if j.status in ACTIVE_STATUSES)

    def resumable(self) -> list[Job]:
        """Interrupted jobs with unfinished work (auto-resumed on service start)."""
        return [j for j in self.jobs.values() if j.status == "interrupted" and _can_resume(j)]

    def resumable_parses(self) -> list[Job]:
        """Jobs whose background parse was cut short by a restart.

        A job uploaded while startup warm-up is still running may already be in
        PARSING status with an active task; never cancel that task by relaunching it.
        """
        return [j for j in self.jobs.values()
                if j.status == PARSING_STATUS and (j.task is None or j.task.done())]

    async def _ensure_model_locked(self, mode: str, exclude: "Job | None" = None) -> None:
        """Validate mode, enforce single-model-at-a-time, switch llama-server if needed.

        Caller must hold ``self._model_lock``.
        """
        if not llm.mode_exists(mode):
            raise JobActionError(400, f"未知模型档位：{mode}（可选 {' / '.join(llm.model_modes())}）")
        if not llm.model_available(mode):
            raise JobActionError(409, llm.mode_missing_message(mode))
        if llm.active_mode() == mode:
            return
        if self.runtime.backend._flights:
            raise JobActionError(409, "模型仍有在飞请求，请等待完成后切换")
        busy = [
            j for j in self.jobs.values()
            if j is not exclude and j.status in ACTIVE_STATUSES
        ]
        if busy:
            cur = busy[0].model or "fast"
            raise JobActionError(
                409,
                f"当前有 {len(busy)} 个任务正在使用「{llm.mode_label(cur)}」翻译，"
                f"请先暂停或等待完成后再切换到「{llm.mode_label(mode)}」",
            )
        try:
            await llm.switch_mode(mode)
            # 后端进程已重启，运行时预热标记失效，下次任务会重新预热。
            self.runtime.invalidate()
        except Exception as e:
            raise JobActionError(500, f"切换模型失败：{e}")

    async def switch_global_mode(self, mode: str) -> None:
        async with self._model_lock:
            await self._ensure_model_locked(mode, exclude=None)

    async def resume(self, job_or_id: "Job | str") -> None:
        """Continue a paused/errored/interrupted job (switching model back if needed)."""
        job = self.jobs.get(job_or_id) if isinstance(job_or_id, str) else job_or_id
        if job is None or self.jobs.get(job.id) is not job:
            raise JobActionError(404, "任务不存在")
        if job.status in ACTIVE_STATUSES:
            raise JobActionError(409, "任务已在翻译中")
        if job.status == PARSING_STATUS:
            raise JobActionError(409, "文档仍在后台解析中，请等待解析完成")
        if job.status == PARSED_STATUS:
            raise JobActionError(409, "任务尚未开始翻译，请选择模型并点击「开始翻译」")
        can = job.status in ("paused", "interrupted", "error") or (
            job.status == "done" and _can_resume(job)
        )
        if not can:
            raise JobActionError(409, "当前没有可继续的工作")
        await self.ensure_layout_current(job)
        mode = job.model or llm.active_mode()
        async with self._model_lock:
            if job.status in ACTIVE_STATUSES or job.status not in ("paused", "interrupted", "error", "done"):
                raise JobActionError(409, "任务状态已变化，请刷新后重试")
            await self._ensure_model_locked(mode, exclude=job)
            job.model = mode
            job.status = "queued"
            job.error = None
            job.force_retranslate = False
            self._emit_job(job)
            self._spawn(job, self._run(job))

    def set_target_lang(self, job_id: str, target_lang: str) -> Job:
        """Update the target language before translation starts (parsing / parsed)."""
        lang = (target_lang or "").strip()
        if lang not in llm.LANG_NAMES:
            raise JobActionError(400, "不支持的目标语言")
        job = self.jobs.get(job_id)
        if job is None:
            raise JobActionError(404, "任务不存在")
        if job.status not in (PARSING_STATUS, PARSED_STATUS):
            raise JobActionError(409, "当前任务已开始或完成翻译，请在「重新翻译」中更换语言")
        if job.target_lang != lang:
            job.target_lang = lang
            self._emit_job(job)
            job._flush_persist_now()
        return job

    async def start_translation(
        self, job_id: str, mode: str | None = None, target_lang: str | None = None
    ) -> Job:
        """Confirm a parsed job and start translating it with the chosen model."""
        job = self.jobs.get(job_id)
        if job is None:
            raise JobActionError(404, "任务不存在")
        if job.status in ACTIVE_STATUSES:
            raise JobActionError(409, "任务正在翻译中")
        if job.status == PARSING_STATUS:
            raise JobActionError(409, "文档仍在后台解析中，请等待解析完成后再选择模型开始翻译")
        if job.status != PARSED_STATUS:
            raise JobActionError(409, "当前状态无需开始翻译；如需重译请使用「重新翻译」")
        lang = (target_lang or "").strip()
        if lang and lang not in llm.LANG_NAMES:
            raise JobActionError(400, "不支持的目标语言")
        await self.ensure_layout_current(job)
        target = (mode or job.model or llm.active_mode()).strip()
        async with self._model_lock:
            if job.status != PARSED_STATUS:
                raise JobActionError(409, "任务状态已变化，请刷新后重试")
            await self._ensure_model_locked(target, exclude=job)
            if lang:
                job.target_lang = lang
            job.model = target
            job.status = "queued"
            job.error = None
            job.force_retranslate = False
            job.stats = {"blocks": 0, "cached": 0, "failed": 0, "kept": 0}
            self._emit_job(job)
            self._spawn(job, self._run(job))
        return job

    async def retranslate_all(
        self,
        job_id: str,
        mode: str | None = None,
        force: bool = True,
        target_lang: str | None = None,
    ) -> Job:
        """Re-translate every block of a document, optionally with another model/language."""
        job = self.jobs.get(job_id)
        if job is None:
            raise JobActionError(404, "任务不存在")
        if job.status in ACTIVE_STATUSES:
            raise JobActionError(409, "任务正在翻译中，请先暂停或等待完成后再重新翻译")
        if job.status == PARSING_STATUS:
            raise JobActionError(409, "文档仍在后台解析中，请等待解析完成后再重新翻译")
        if not job.blocks:
            raise JobActionError(409, "文档尚未解析完成，无法重新翻译")
        lang = (target_lang or "").strip()
        if lang and lang not in llm.LANG_NAMES:
            raise JobActionError(400, "不支持的目标语言")
        await self.ensure_layout_current(job)
        target = (mode or job.model or llm.active_mode()).strip()
        async with self._model_lock:
            if job.status in ACTIVE_STATUSES or job.status == PARSING_STATUS:
                raise JobActionError(409, "任务状态已变化，请刷新后重试")
            await self._ensure_model_locked(target, exclude=job)
            if lang:
                job.target_lang = lang
            old_task = job.task
            if old_task is not None and not old_task.done():
                old_task.cancel()
                try:
                    await asyncio.wait_for(old_task, timeout=5.0)
                except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    pass
            for b in job.blocks.values():
                if b.get("hidden"):
                    continue
                b.update(status="pending", dst="", error="", cached=False, kept=False)
                tbl = b.get("table")
                if isinstance(tbl, dict):
                    for c in tbl.get("cells") or []:
                        c.update(dst="", status="", error="", kept=False)
            job.model = target
            job.status = "queued"
            job.error = None
            job.force_retranslate = bool(force)
            job.translation_context = None
            job.stats = {"blocks": 0, "cached": 0, "failed": 0, "kept": 0}
            job.emit("job_reset", id=job.id, model=target, blocks_total=sum(1 for b in job.blocks.values() if not b.get("hidden")))
            self._emit_job(job)
            self._spawn(job, self._run(job))
        return job

    def pause(self, job_id: str) -> str:
        job = self.jobs.get(job_id)
        if job is None:
            return "missing"
        if job.status not in ACTIVE_STATUSES:
            return "invalid"
        job.status = "paused"
        self._emit_job(job)
        if job.task is not None and not job.task.done():
            job.task.cancel()
        return "ok"

    async def delete(self, job_id: str) -> bool:
        job = self.jobs.pop(job_id, None)
        if job is None:
            return False
        job.status = "deleted"
        task = job.task
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=8.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        job.emit("job_deleted", id=job_id, filename=job.filename)
        await SNAPSHOTS.barrier(job.dir / "job.json")
        await asyncio.to_thread(shutil.rmtree, job.dir, True)
        try:
            job.pdf_path.unlink()
        except Exception:
            pass
        names = {f"{job_id}.zip", f"{job_id}-lite.zip"}
        names.update(path.name for path in ARCHIVES.glob(f"{job_id}-*.zip"))
        for name in names:
            try:
                (ARCHIVES / name).unlink()
            except Exception:
                pass
        return True

    def _emit_job(self, job: Job) -> None:
        total, finished = _block_totals(job)
        if job._logged_status != job.status:
            job._logged_status = job.status
            print(
                f"[job {job.id}] status={job.status} model={job.model} "
                f"pages={len(job.pages)}/{job.page_count} blocks={finished}/{total}",
                flush=True,
            )
        job.emit(
            "job",
            id=job.id,
            filename=job.filename,
            page_count=job.page_count,
            target_lang=job.target_lang,
            model=job.model,
            status=job.status,
            error=job.error,
            can_resume=_can_resume(job),
            blocks_total=total,
            blocks_done=finished,
        )

    # ------------------------------------------------------------------ public

    def create_job(self, filename: str, target_lang: str, model: str | None = None) -> Job:
        jid = uuid.uuid4().hex[:10]
        job = Job(jid, os.path.basename(filename), target_lang, time.time(), model or llm.active_mode())
        job.dir.mkdir(parents=True, exist_ok=True)
        self.jobs[jid] = job
        job._persist()
        return job

    async def launch_streaming(self, job: Job, mode: str):
        async with self._model_lock:
            await self._ensure_model_locked(mode, exclude=job)
            job.model = mode
            job.status = "queued"
            self._emit_job(job)
            self._spawn(job, self._run(job))

    def launch_parse(self, job: Job) -> None:
        """Start background parsing (OCR/text extraction, page rendering, layout blocks)."""
        self._spawn(job, self._run_parse(job))

    def launch(self, job: Job) -> None:
        """Backward-compatible alias: start parsing (translation now requires confirmation)."""
        self.launch_parse(job)

    def _spawn(self, job: Job, coro) -> None:
        old = job.task
        if old is not None and not old.done():
            old.cancel()
        task = asyncio.create_task(coro)
        job.task = task
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def list_jobs(self) -> list[dict]:
        items = sorted(self.jobs.values(), key=lambda j: j.created_at, reverse=True)
        out = []
        for j in items[:30]:
            total, finished = _block_totals(j)
            out.append(
                {
                    "id": j.id,
                    "filename": j.filename,
                    "status": j.status,
                    "error": j.error,
                    "page_count": j.page_count,
                    "target_lang": j.target_lang,
                    "created_at": j.created_at,
                    "model": j.model,
                    "stats": j.stats,
                    "blocks_total": total,
                    "blocks_done": finished,
                    "can_resume": _can_resume(j),
                }
            )
        return out

    async def ensure_layout_current(self, job_or_id: "Job | str") -> None:
        """Run the one-time layout migration lazily (before serving old jobs)."""
        job = self.jobs.get(job_or_id) if isinstance(job_or_id, str) else job_or_id
        if job is None or job.layout_rev >= LAYOUT_REV or not job.pages:
            return
        if job.status in ACTIVE_STATUSES or job.status == PARSING_STATUS:
            return
        lock = self._migrate_locks.setdefault(job.id, asyncio.Lock())
        async with lock:
            if job.layout_rev >= LAYOUT_REV:
                return
            try:
                migrated = await self.parser.call(_migrate_job_layout, self._layout_input(job))
            except Exception as e:
                print(f"[job {job.id}] layout migration skipped: {e}", flush=True)
                return
            if migrated is None:
                return
            new_blocks, figs_by_page = migrated
            # Atomic swap on the event loop; snapshots taken meanwhile stay consistent.
            job.blocks = new_blocks
            for no, figs in figs_by_page.items():
                if no in job.pages:
                    job.pages[no]["figures"] = figs
            job.layout_rev = LAYOUT_REV
            try:
                job._persist()
            except Exception:
                pass
            print(f"[job {job.id}] layout migrated to rev {LAYOUT_REV}", flush=True)

    async def ensure_layout(self, job_id: str) -> dict[str, list[float]] | None:
        """Return block id -> bbox map; backfill (and persist) bboxes missing in old jobs."""
        job = self.jobs.get(job_id)
        if job is None:
            return None
        await self.ensure_layout_current(job)
        need = [
            b
            for b in job.blocks.values()
            if not b.get("hidden")
            and not (isinstance(b.get("bbox"), (list, tuple)) and len(b["bbox"]) == 4)
        ]
        if need and job.pdf_path.exists():
            try:
                found = await self.parser.call(_compute_layout_bboxes, self._layout_input(job))
            except Exception:
                found = {}
            changed = False
            for b in need:
                if b["id"] in found:
                    b["bbox"] = found[b["id"]]
                    changed = True
            if changed:
                try:
                    job._persist()
                except Exception:
                    pass
        return {
            b["id"]: list(b["bbox"])
            for b in job.blocks.values()
            if not b.get("hidden") and isinstance(b.get("bbox"), (list, tuple)) and len(b["bbox"]) == 4
        }

    def retranslate(self, job_id: str, block_id: str) -> str:
        """Re-translate a single block (keep everything else)."""
        job = self.jobs.get(job_id)
        if job is None:
            return "missing"
        blk = job.blocks.get(block_id)
        if blk is None or blk.get("hidden"):
            return "missing"
        if job.status in ACTIVE_STATUSES:
            return "busy"
        if job.status in (PARSING_STATUS, PARSED_STATUS, "deleted"):
            return "invalid"
        blk.update(status="pending", dst="", error="")
        if job.status == "paused":
            self._emit_job(job)
            return "ok"
        task = asyncio.create_task(self._safe_retranslate(job, blk))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return "ok"

    # --------------------------------------------------------------- internals

    def _fail_job(self, job: Job, message: str) -> None:
        job.status = "error"
        job.error = message
        print(f"[job {job.id}] error: {message}", flush=True)
        total, finished = _block_totals(job)
        job.emit(
            "job_error",
            error=message,
            can_resume=_can_resume(job),
            blocks_total=total,
            blocks_done=finished,
        )

    async def _safe_retranslate(self, job: Job, blk: dict) -> None:
        mode = job.model or llm.active_mode()
        try:
            async with self._model_lock:
                await self._ensure_model_locked(mode, exclude=job)
            await self.runtime.ensure_ready()
        except JobActionError as e:
            if job.status == "deleted":
                return
            blk.update(status="error", error=e.message)
            job.emit("fail", id=blk["id"], error=e.message)
            return
        except Exception as e:
            if job.status == "deleted":
                return
            blk.update(status="error", error=str(e))
            job.emit("fail", id=blk["id"], error=str(e))
            return
        if job.status == "deleted":
            return
        async with self.workers:
            await self._translate_block(
                job,
                {"id": blk["id"], "src": blk["src"], "kind": blk.get("kind", "text")},
                {"blocks": 0, "cached": 0, "failed": 0},
                force=True,
            )

    def _reset_streaming(self, job: Job) -> None:
        for b in job.blocks.values():
            if b.get("status") == "streaming":
                b.update(status="pending", dst="", error="")

    # ----------------------------------------------------------- parse phase

    async def _iter_parse_missing(self, job: Job, page_count: int):
        """Parse every page that has no metadata yet (page image + text/OCR blocks)."""
        for i in range(page_count):
            no = i + 1
            if no in job.pages:
                continue
            if job.status == "deleted":
                return
            try:
                meta, raw_blocks = await self.parser.parse_page(job.pdf_path, i, job.dir)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                job.emit("page_error", no=no, error=str(e))
                continue
            page = {
                "no": no,
                "img": f"/api/jobs/{job.id}/pages/{no}",
                "ocr": bool(meta.get("ocr")),
                "width": meta.get("width", 0),
                "height": meta.get("height", 0),
                "figures": meta.get("figures") or [],
            }
            job.pages[no] = page
            briefs = []
            for k, rb in enumerate(raw_blocks):
                bid = f"p{no}b{k + 1}"
                if bid in job.blocks:
                    continue
                entry = {
                    "id": bid,
                    "page": no,
                    "src": rb["text"],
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
                    entry["table"] = rb["table"]
                job.blocks[bid] = entry
                brief = {
                    "id": bid,
                    "page": no,
                    "src": rb["text"],
                    "kind": rb.get("kind", "text"),
                    "bbox": rb.get("bbox"),
                    "size": rb.get("size"),
                    "translate": bool(rb.get("translate", True)),
                }
                if rb.get("table"):
                    brief["table"] = rb["table"]
                briefs.append(brief)
            job.emit("page", page=page, blocks=briefs)
            yield briefs

    async def _parse_missing(self, job: Job, page_count: int):
        async for _ in self._iter_parse_missing(job, page_count):
            pass

    async def _run_parse(self, job: Job) -> None:
        """Background parsing only: no LLM calls, ends in status ``parsed`` awaiting confirmation."""
        try:
            page_count = await self.parser.page_count(job.pdf_path)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if job.status != "deleted":
                self._fail_job(job, f"无法打开 PDF：{e}")
            return
        cancelled = False
        try:
            async with self.parse_sem:
                if job.status == "deleted":
                    return
                if job.page_count <= 0:
                    job.page_count = page_count
                job.status = PARSING_STATUS
                job.error = None
                job.stats = {}
                self._emit_job(job)
                await self._parse_missing(job, page_count)
                if len(job.pages) < page_count:
                    raise RuntimeError("部分页面解析失败，可继续任务以重试缺失页面")
                if job.status == "deleted":
                    return
                for b in job.blocks.values():
                    if b.get("hidden"):
                        continue
                    b.update(status="pending", dst="", cached=False, error="")
                job.status = PARSED_STATUS
                self._emit_job(job)
                print(
                    f"[job {job.id}] parsed pages={job.page_count} blocks={len(job.blocks)} "
                    f"(waiting for model confirmation)",
                    flush=True,
                )
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as e:
            if job.status != "deleted":
                self._fail_job(job, f"解析失败：{type(e).__name__}: {e}")
        finally:
            _ = cancelled

    # ------------------------------------------------------- translate phase

    async def _run(self, job: Job) -> None:
        try:
            await self.runtime.ensure_ready()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if job.status in ("paused", "deleted"):
                return
            self._fail_job(job, str(e))
            return
        if job.status in ("paused", "deleted"):
            return
        try:
            async with self.workers:
                if job.status in ("paused", "deleted"):
                    return
                await self._process(job)
        except asyncio.CancelledError:
            if job.status == "paused":
                self._reset_streaming(job)
                self._emit_job(job)
                return
            raise

    @staticmethod
    def _layout_input(job):
        return SimpleNamespace(pdf_path=job.pdf_path, dir=job.dir,
                               pages=copy.deepcopy(job.pages), blocks=copy.deepcopy(job.blocks))

    async def close(self):
        for job in self.jobs.values():
            if job._persist_timer is not None:
                job._persist_timer.cancel()
                job._persist_timer = None
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for job in self.jobs.values():
            if job._dirty:
                job._persist()
        await self.runtime.backend.close()
        await self.parser.close()
        await SNAPSHOTS.flush()

    async def _process(self, job: Job) -> None:
        stats = job.stats if isinstance(job.stats, dict) else {}
        for k in ("blocks", "cached", "failed", "kept"):
            stats.setdefault(k, 0)
        t0 = time.monotonic()
        try:
            if not job.page_count:
                job.page_count = await self.parser.page_count(job.pdf_path)
            job.status = "processing"
            job.error = None
            self._emit_job(job)
            if job.translation_context is None:
                terms, gl_hash = self.scheduler._glossary_snapshot()
                job.translation_context = {"terms": terms, "hash": gl_hash}
            n_workers = max(1, min(llm.IN_JOB, 4))
            pipe = Pipeline("document-translation")
            source = pipe.channel(cap=n_workers * 2, name="parsed-blocks")

            async def produce():
                # Existing blocks first, then parse missing pages while consumers run.
                for blk in list(job.blocks.values()):
                    if not blk.get("hidden") and blk.get("status") == "pending":
                        yield {"id": blk["id"]}
                async for blocks in self._iter_parse_missing(job, job.page_count):
                    for blk in blocks:
                        yield {"id": blk["id"]}

            async def translate(item, ctx):
                await self._translate_block(job, item, stats)

            pipe.sink(Sink("translate", translate, workers=n_workers), source)
            await pipe.run(source, produce(), PipelineContext(
                job_id=job.id, should_cancel=lambda: job.status in ("paused", "deleted")))
            if len(job.pages) < job.page_count:
                raise RuntimeError("部分页面解析失败，已完成的译文已保留，请继续任务重试")
            stats["seconds"] = round(stats.get("seconds", 0.0) + time.monotonic() - t0, 1)
            job.stats = stats
            job.force_retranslate = False
            job.status = "done"
            self.runtime._completed += 1
            job.emit("job_done", status="done", stats=stats, can_resume=_can_resume(job))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.runtime._failed += 1
            self._fail_job(job, f"{type(e).__name__}: {e}")

    def _keep_block(self, job: Job, blk: dict, stats: dict | None = None) -> None:
        """Mark a non-translatable block (numbers/formulas) done with its source intact."""
        bid = blk["id"]
        tbl = blk.get("table")
        if isinstance(tbl, dict):
            for c in tbl.get("cells") or []:
                c["dst"] = c.get("src", "")
                c["status"] = "done"
                c["kept"] = True
                c.pop("error", None)
        blk.update(dst=blk.get("src", ""), status="done", cached=False, error="", kept=True)
        if stats is not None:
            stats["blocks"] = stats.get("blocks", 0) + 1
            stats["kept"] = stats.get("kept", 0) + 1
        job.emit("start", id=bid)
        job.emit(
            "done",
            id=bid,
            text=blk.get("dst", ""),
            cached=False,
            kept=True,
            table=(blk.get("table") if isinstance(tbl, dict) else None),
        )

    async def _translate_block(self, job: Job, item: dict, stats: dict, force: bool = False) -> None:
        """翻译单个块：委托 core 调度内核，本层只保留 Job 统计语义。

        内核负责分块/重试/缓存/表格/事件；这里把内核返回的 TranslationResult
        映射回 job 的 stats（blocks/cached/failed/kept），与重构前统计口径一致。
        """
        bid = item["id"]
        blk = job.blocks.get(bid)
        if blk is None:
            return
        if job.status in ("paused", "deleted"):
            return

        result = await self.scheduler.translate_block(
            blk,
            job.target_lang,
            on_event=lambda type_, **payload: job.emit(type_, **payload),
            policy=DispatchPolicy(transient_retries=TRANSIENT_RETRIES),
            should_cancel=lambda: job.status in ("paused", "deleted"),
            force=force or bool(getattr(job, "force_retranslate", False)),
            model_id=llm.model_id_for_mode(job.model),
            glossary_snapshot=(job.translation_context["terms"], job.translation_context["hash"]) if job.translation_context and not force else None,
        )
        # 统计口径与重构前一致：每个块 blocks +1；命中缓存 cached +1；失败 failed +1；
        # 保留块（translate=False）在 _keep_block 里额外 kept +1。
        stats["blocks"] = stats.get("blocks", 0) + 1
        if result.cached:
            stats["cached"] = stats.get("cached", 0) + 1
        if result.error:
            stats["failed"] = stats.get("failed", 0) + 1

