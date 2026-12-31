"""FastAPI entry point for the local document translation reader."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import copy
import hashlib
import secrets
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, Header
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from yi.application import archive
from yi.domain import llm
from yi.application.jobs import ARCHIVES, SUB_QUEUE_MAX, JobActionError, JobManager, SNAPSHOTS
from yi.infra.paths import RESOURCE_ROOT, DATA
from yi.infra.platform_support import FileLock

BASE = RESOURCE_ROOT
STATIC = BASE / "static"
MAX_UPLOAD_BYTES = 300 * 1024 * 1024


manager: JobManager | None = None
_instance_lock = None
_archive_locks = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    global manager, _instance_lock
    _instance_lock = FileLock(DATA / "instance.lock")
    if not _instance_lock.acquire():
        raise RuntimeError(f"另一个译阅实例正在使用 {DATA}")
    try:
        manager = JobManager()
        await asyncio.to_thread(llm.init_cache)
    except BaseException:
        _instance_lock.release()
        raise
    print(f"[device] {llm.device_banner()}", flush=True)
    print(
        f"[model] {llm.ACTIVE_MODE} · {llm.MODEL_ID} · ctx {llm.LLAMA_CTX} "
        f"({llm.slot_ctx()} / slot) · parallel {llm.PARALLEL} job(s) × {llm.IN_JOB} block(s)",
        flush=True,
    )

    async def warm() -> None:
        try:
            if os.environ.get("YI_WARM", "1") != "0":
                await manager.runtime.ensure_ready()
        except Exception as e:
            print(f"[warn] 翻译服务预热失败: {e}", flush=True)
        for job in manager.resumable_parses():
            manager.launch_parse(job)
        for job in manager.resumable():
            try:
                await manager.resume(job)
            except JobActionError as e:
                print(f"[warn] 任务 {job.id} 未自动继续：{e.message}", flush=True)
            except Exception as e:
                print(f"[warn] 任务 {job.id} 自动继续失败：{e}", flush=True)

    warm_task = asyncio.create_task(warm())
    try:
        yield
    finally:
        warm_task.cancel()
        await asyncio.gather(warm_task, return_exceptions=True)
        try:
            await manager.close()
        finally:
            await asyncio.to_thread(llm.stop_server)
            await llm.close_client()
            await asyncio.to_thread(llm.close_cache)
            _instance_lock.release()


app = FastAPI(title="译阅 · 本地文献翻译", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/api/health")
async def health():
    return {"product": "yi", "version": "0.2.0", "ready": manager is not None, "instance_id": os.environ.get("YI_INSTANCE_ID", "") }


@app.post("/api/system/shutdown")
async def shutdown(x_yi_token: str = Header(default="")):
    token = os.environ.get("YI_DESKTOP_TOKEN", "")
    if not token or not secrets.compare_digest(token, x_yi_token):
        raise HTTPException(403, "仅桌面宿主可以停止服务")
    callback = getattr(app.state, "request_shutdown", None)
    if callback is None:
        raise HTTPException(409, "当前服务不支持此停止方式")
    callback()
    return {"ok": True}


_VERSIONED_ASSETS = (
    "brand/yi-mark.svg",
    "summit/theme/tokens.css",
    "summit/theme/light.css",
    "summit/theme/fonts.css",
    "summit/theme/primitives.css",
    "style.css",
    "app.js",
)


def _asset_version() -> str:
    h = hashlib.sha256()
    matched = False
    for rel in _VERSIONED_ASSETS:
        path = STATIC / rel
        if path.is_file():
            try:
                h.update(rel.encode("utf-8"))
                h.update(path.read_bytes())
                matched = True
            except OSError:
                continue
    return h.hexdigest()[:12] if matched else "1"


@app.get("/setup")
async def setup_page() -> HTMLResponse:
    try:
        html = (STATIC / "setup.html").read_text(encoding="utf-8")
    except Exception:
        raise HTTPException(status_code=500, detail="setup.html 缺失")
    html = html.replace("__ASSET_VER__", _asset_version())
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/")
async def index() -> HTMLResponse:
    """Serve index.html with a content-derived asset version (no stale JS/CSS after edits)."""
    try:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
    except Exception:
        raise HTTPException(status_code=500, detail="index.html 缺失")
    html = html.replace("__ASSET_VER__", _asset_version())
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/api/meta")
async def meta() -> dict:
    status = llm.server_status()
    status["running"] = await llm.server_healthy(1.0)
    return {
        "model": llm.MODEL_ID,
        "model_modes": llm.model_modes_info(),
        "languages": llm.LANG_NAMES,
        "llm": status,
        "workers": manager.summary(),
        "runtime": manager.runtime.stats(),
        "cache": await asyncio.to_thread(llm.cache_stats),
        "product": "yi",
        "version": "0.2.0",
        "persistence_errors": dict(SNAPSHOTS.errors),
    }


class ModelBody(BaseModel):
    mode: str


@app.get("/api/model")
async def get_model() -> dict:
    info = llm.model_modes_info()
    info["running"] = await llm.server_healthy(1.0)
    info["model"] = llm.MODEL_ID
    return info


@app.post("/api/model")
async def switch_model(body: ModelBody) -> dict:
    mode = (body.mode or "").strip()
    if not llm.mode_exists(mode):
        raise HTTPException(status_code=400, detail=f"未知模型档位（可选 {' / '.join(llm.model_modes())}）")
    if mode != llm.active_mode():
        try:
            await manager.switch_global_mode(mode)
        except JobActionError as e:
            raise HTTPException(status_code=e.code, detail=e.message)
    info = llm.model_modes_info()
    info["running"] = await llm.server_healthy(1.0)
    info["model"] = llm.MODEL_ID
    return {"ok": True, **info}


# Model setup and resumable downloads used by the desktop first-run page.
_model_installs = {}


async def _reload_models():
    async with manager._model_lock:
        old_path = llm.MODEL_PATH
        old_revision = llm._cfg("model_revisions", llm.active_mode())
        llm.refresh_models()
        if manager.active_count() or manager.runtime.backend._flights:
            return False
        async with manager.runtime._ready_lock:
            new_path = llm._resolve_model_path(llm.active_mode())
            if new_path != old_path or llm._cfg("model_revisions", llm.active_mode()) != old_revision:
                await asyncio.to_thread(llm.stop_server)
                llm._apply_mode(llm.active_mode())
                manager.runtime.invalidate()
    return True


@app.get("/api/models/setup")
async def model_setup():
    from yi.domain.model_manager import catalog
    return {"models": llm.model_modes_info(), "downloads": {
        mode: {k: v for k, v in state.items() if k != "cancel"}
        for mode, state in _model_installs.items()},
        "catalog": {mode: {"bytes": item["bytes"], "filename": item["filename"]}
                    for mode, item in catalog().items()}}


@app.post("/api/models/reload")
async def reload_models():
    applied = await _reload_models()
    return {"applied": applied, "models": llm.model_modes_info()}


@app.post("/api/models/{mode}/install")
async def install_model_route(mode: str):
    from yi.domain.model_manager import catalog, install_model
    if mode not in catalog():
        raise HTTPException(400, "未知模型档位")
    if _model_installs.get(mode, {}).get("status") == "downloading":
        return {"ok": True}
    state = {"status": "downloading", "received": 0, "total": catalog()[mode]["bytes"], "cancel": threading.Event()}
    _model_installs[mode] = state
    loop = asyncio.get_running_loop()

    def progress(received, total):
        loop.call_soon_threadsafe(state.update, {"received": received, "total": total})

    async def run():
        work = asyncio.create_task(asyncio.to_thread(install_model, mode, progress, state["cancel"]))
        try:
            await asyncio.shield(work)
            state.update(status="installed", applied=await _reload_models())
        except asyncio.CancelledError:
            state["cancel"].set()
            await asyncio.gather(work, return_exceptions=True)
            raise
        except Exception as error:
            state.update(status="error", error=str(error))
    task = asyncio.create_task(run())
    manager.tasks.add(task)
    task.add_done_callback(manager.tasks.discard)
    return {"ok": True}


# --------------------------------------------------------------------------- cache


@app.get("/api/cache")
async def get_cache() -> dict:
    return await asyncio.to_thread(llm.cache_stats)


class CachePruneBody(BaseModel):
    older_than_days: float | None = None


@app.post("/api/cache/prune")
async def prune_cache(body: CachePruneBody) -> dict:
    if body.older_than_days is None or body.older_than_days < 0:
        raise HTTPException(status_code=400, detail="请提供 older_than_days（>=0，0 表示全部清空）")
    removed = await asyncio.to_thread(llm.cache_prune, body.older_than_days)
    return {"removed": removed, **(await asyncio.to_thread(llm.cache_stats))}


@app.delete("/api/cache")
async def clear_cache() -> dict:
    removed = await asyncio.to_thread(llm.cache_clear)
    return {"removed": removed, **(await asyncio.to_thread(llm.cache_stats))}


# ---------------------------------------------------------------------------- jobs


@app.post("/api/jobs")
async def create_job(file: UploadFile = File(...), target_lang: str = Form("zh"),
                     auto_translate: bool = Form(False), model: str = Form("fast")) -> dict:
    if target_lang not in llm.LANG_NAMES:
        raise HTTPException(status_code=400, detail="不支持的目标语言")
    if auto_translate and (not llm.mode_exists(model) or not llm.model_available(model)):
        raise HTTPException(409, "所选翻译模型尚未准备好，请先在设置中安装模型")
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="目前仅支持 PDF 文件")
    job = manager.create_job(filename, target_lang)

    def _save() -> int:
        with open(job.pdf_path, "wb") as out:
            size = 0
            while chunk := file.file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise ValueError("文件超过 300MB")
                out.write(chunk)
        return size

    try:
        size = await asyncio.to_thread(_save)
    except Exception as e:
        shutil.rmtree(job.dir, ignore_errors=True)
        job.pdf_path.unlink(missing_ok=True)
        manager.jobs.pop(job.id, None)
        raise HTTPException(status_code=400 if isinstance(e, ValueError) else 500, detail=f"保存上传文件失败: {e}")

    def _valid_pdf() -> bool:
        with open(job.pdf_path, "rb") as f:
            return f.read(5) == b"%PDF-"

    if size == 0 or size > MAX_UPLOAD_BYTES or not await asyncio.to_thread(_valid_pdf):
        shutil.rmtree(job.dir, ignore_errors=True)
        job.pdf_path.unlink(missing_ok=True)
        manager.jobs.pop(job.id, None)
        raise HTTPException(status_code=400, detail="不是有效的 PDF 文件，或文件超过 300MB")

    if auto_translate:
        try:
            await manager.launch_streaming(job, model)
        except JobActionError as error:
            # Retain the uploaded document as a parse-only task if its chosen model
            # is currently unavailable/busy; do not strand an untracked upload.
            manager.launch_parse(job)
            return {"id": job.id, "status": job.status, "notice": error.message}
    else:
        manager.launch_parse(job)
    return {"id": job.id, "status": job.status}


@app.get("/api/jobs")
async def list_jobs() -> dict:
    return {"jobs": manager.list_jobs(), "workers": manager.summary()}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str) -> dict:
    job = manager.jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    await manager.ensure_layout_current(job)
    return job.snapshot()


class LanguageBody(BaseModel):
    target_lang: str


@app.post("/api/jobs/{job_id}/language")
async def set_job_language(job_id: str, body: LanguageBody) -> dict:
    """Change the target language before translation (parsing / parsed)."""
    try:
        job = manager.set_target_lang(job_id, body.target_lang)
    except JobActionError as e:
        raise HTTPException(status_code=e.code, detail=e.message)
    return {"ok": True, "id": job.id, "target_lang": job.target_lang}


@app.post("/api/jobs/{job_id}/layout")
async def job_layout(job_id: str) -> dict:
    blocks = await manager.ensure_layout(job_id)
    if blocks is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"blocks": blocks}


@app.get("/api/jobs/{job_id}/pages/{page_no}")
async def get_page_image(job_id: str, page_no: int) -> FileResponse:
    job = manager.jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    path = job.dir / f"page-{page_no:03d}.png"
    if not path.exists():
        raise HTTPException(status_code=404, detail="页面尚未就绪")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/jobs/{job_id}/events")
async def job_events(job_id: str, request: Request, after: int = 0) -> StreamingResponse:
    job = manager.jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    hdr = request.headers.get("last-event-id")
    if hdr and hdr.strip().isdigit():
        after = max(after, int(hdr.strip()))
    q: asyncio.Queue = asyncio.Queue(maxsize=SUB_QUEUE_MAX)
    job.subs.add(q)

    async def gen():
        sent = after
        try:
            if after > job.seq or (after and (not job.history or after < job.history[0]["seq"] - 1)):
                yield "data: " + json.dumps({"type": "resync", "seq": job.seq}) + "\n\n"
                return
            for ev in list(job.history):
                if ev["seq"] > sent:
                    sent = ev["seq"]
                    yield f"id: {ev['seq']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    if ev["type"] in ("job_done", "job_error", "job_deleted"):
                        return
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=12.0)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                if ev is None:
                    break
                if ev["seq"] <= sent:
                    continue
                sent = ev["seq"]
                yield f"id: {ev['seq']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                if ev["type"] in ("job_done", "job_error", "job_deleted"):
                    break
        finally:
            job.subs.discard(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/jobs/{job_id}/pause")
async def pause_job(job_id: str) -> dict:
    result = manager.pause(job_id)
    if result == "missing":
        raise HTTPException(status_code=404, detail="任务不存在")
    if result == "invalid":
        raise HTTPException(status_code=409, detail="当前状态无法暂停（仅排队中或翻译中的任务可暂停）")
    return {"ok": True}


@app.post("/api/jobs/{job_id}/resume")
async def resume_job(job_id: str) -> dict:
    try:
        await manager.resume(job_id)
    except JobActionError as e:
        raise HTTPException(status_code=e.code, detail=e.message)
    return {"ok": True}


class TranslateBody(BaseModel):
    model: str | None = None
    target_lang: str | None = None


@app.post("/api/jobs/{job_id}/translate")
async def translate_job(job_id: str, body: TranslateBody | None = None) -> dict:
    """Confirm a parsed job and start translating with the selected model/language."""
    mode = (body.model if body is not None else None) or None
    lang = (body.target_lang if body is not None else None) or None
    try:
        job = await manager.start_translation(job_id, mode, lang)
    except JobActionError as e:
        raise HTTPException(status_code=e.code, detail=e.message)
    return {"ok": True, "id": job.id, "model": job.model, "target_lang": job.target_lang, "status": job.status}


class RetranslateAllBody(BaseModel):
    model: str | None = None
    target_lang: str | None = None
    force: bool = True


@app.post("/api/jobs/{job_id}/retranslate")
async def retranslate_job(job_id: str, body: RetranslateAllBody | None = None) -> dict:
    """Re-translate the whole document (optionally with another model/language)."""
    mode = (body.model if body is not None else None) or None
    lang = (body.target_lang if body is not None else None) or None
    force = bool(body.force) if body is not None else True
    try:
        job = await manager.retranslate_all(job_id, mode, force=force, target_lang=lang)
    except JobActionError as e:
        raise HTTPException(status_code=e.code, detail=e.message)
    return {"ok": True, "id": job.id, "model": job.model, "target_lang": job.target_lang, "status": job.status}


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str) -> dict:
    if not await manager.delete(job_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True}


@app.get("/api/jobs/{job_id}/archive")
async def archive_job(job_id: str, light: bool = False) -> FileResponse:
    job = manager.jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    await manager.ensure_layout_current(job)
    try:
        lock = _archive_locks.setdefault((job.id, light), asyncio.Lock())
        async with lock:
            snapshot = copy.deepcopy(job.snapshot())
            path = await asyncio.to_thread(archive.build_archive, job, ARCHIVES, not light, snapshot)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"生成归档失败: {e}")
    stem = archive.safe_stem(job.filename)
    fname = f"{stem}_{job.target_lang}{'_lite' if light else ''}.zip"
    return FileResponse(
        path,
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=\"document_{job.id}.zip\"; filename*=UTF-8''{quote(fname)}",
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/jobs/{job_id}/blocks/{block_id}/retranslate")
async def retranslate(job_id: str, block_id: str) -> dict:
    result = manager.retranslate(job_id, block_id)
    if result == "missing":
        raise HTTPException(status_code=404, detail="任务或段落不存在")
    if result == "busy":
        raise HTTPException(status_code=409, detail="任务正在翻译中，请先暂停后再重试该段")
    if result == "invalid":
        raise HTTPException(status_code=409, detail="任务尚未确认翻译，请先选择模型并开始翻译")
    return {"ok": True}


class GlossaryBody(BaseModel):
    terms: list[dict] = []


@app.get("/api/glossary")
async def read_glossary() -> dict:
    return {"terms": llm.get_glossary()}


@app.post("/api/glossary")
async def write_glossary(body: GlossaryBody) -> dict:
    return {"terms": llm.save_glossary(body.terms)}

