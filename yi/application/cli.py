#!/usr/bin/env python3
"""译阅 CLI：供人和 AI 复用的本地文献翻译命令行工具（仅依赖 Python 标准库）。

用法示例（源码运行在项目根目录，发行版用 yi.exe）：
  ./scripts/yi status
  ./scripts/yi upload paper.pdf                  # 上传后先在后台解析（OCR/文本）
  ./scripts/yi translate 89cb4e9d81 --model quality --wait   # 确认模型并开始翻译
  ./scripts/yi upload paper.pdf --model fast --wait  # 解析完成后直接用指定模型翻译并等待
  ./scripts/yi retranslate 89cb4e9d81 --model fast --yes --wait  # 换模型重新翻译整篇
  ./scripts/yi list --json
  ./scripts/yi show 89cb4e9d81 --blocks
  ./scripts/yi export 89cb4e9d81 --format md
  ./scripts/yi pause 89cb4e9d81 / ./scripts/yi resume 89cb4e9d81
  ./scripts/yi archive 89cb4e9d81 -o paper_zh.zip
  ./scripts/yi delete 89cb4e9d81 --yes
  ./scripts/yi glossary list | set terms.txt | add SOURCE TARGET

环境变量：YI_URL（默认 http://127.0.0.1:8000）
退出码：0 成功；1 错误；2 任务未完成（暂停/排队中）；3 翻译任务失败；4 等待超时
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DEFAULT_URL = os.environ.get("YI_URL", "http://127.0.0.1:8000").rstrip("/")
BASE_URL = DEFAULT_URL
JSON_OUT = False
SCHEMA_VERSION = 1

LANG_NAMES = {
    "zh": "简体中文",
    "en": "English",
    "ja": "日本語",
    "ko": "한국어",
    "de": "Deutsch",
    "fr": "Français",
}
STATUS_LABEL = {
    "parsing": "解析中",
    "parsed": "待翻译",
    "queued": "排队中",
    "processing": "翻译中",
    "paused": "已暂停",
    "done": "已完成",
    "error": "出错",
    "interrupted": "已中断",
}
MODEL_LABEL = {
    "fast": "标准 Hy-MT3 1.8B",
    "quality": "高质量 Hy-MT3 7B",
}


class CliError(Exception):
    pass


# Never route localhost requests through system HTTP proxies.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def die(msg: str, code: int = 1) -> "NoReturn":  # type: ignore[name-defined]
    print(f"错误：{msg}", file=sys.stderr)
    raise SystemExit(code)


def _http(method: str, path: str, data: bytes | None = None, headers: dict | None = None,
          timeout: float = 60.0) -> tuple[int, dict, bytes]:
    url = BASE_URL + path
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")
        detail = body
        try:
            j = json.loads(body)
            if isinstance(j, dict) and j.get("detail"):
                detail = str(j["detail"])
        except Exception:
            pass
        raise CliError(f"HTTP {e.code}：{detail}")
    except urllib.error.URLError as e:
        raise CliError(
            f"无法连接本地服务 {BASE_URL}（{e.reason}）。请先在项目目录运行 ./scripts/start.sh，"
            f"或用 --url / YI_URL 指定正确地址。"
        )


def api_json(method: str, path: str, payload: dict | None = None, timeout: float = 60.0):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    _st, _hd, body = _http(method, path, data=data, headers=headers, timeout=timeout)
    try:
        return json.loads(body.decode("utf-8"))
    except Exception:
        raise CliError("服务返回了无法解析的数据")


def jid(path_id: str) -> str:
    return urllib.parse.quote(path_id, safe="")


def emit(obj, text: str | None = None) -> None:
    if JSON_OUT:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    elif text is not None:
        print(text)


# ----------------------------------------------------------------- commands


def cmd_status(args) -> int:
    meta = api_json("GET", "/api/meta")
    meta = {**meta, "schema_version": SCHEMA_VERSION}
    llm = meta.get("llm") or {}
    w = meta.get("workers") or {}
    running = bool(llm.get("running"))
    device = "GPU 加速" if llm.get("gpu") else (
        "CPU 回退" if llm.get("preferred") == "gpu" else "CPU 推理"
    )
    gpu_name = llm.get("gpu_name") or ""
    modes = meta.get("model_modes") or {}
    lines = [
        f"服务：{'在线' if running else '翻译服务未就绪'}  {llm.get('url', '')}",
        f"模型：{modes.get('active_label') or meta.get('model', '')}（{meta.get('model', '')}；"
        f"{llm.get('threads', '?')} 线程，上下文 {llm.get('ctx', '?')}（每槽 {llm.get('slot_ctx', '?')}），"
        f"{llm.get('parallel', '?')} 个并行槽位）",
        f"设备：{device}" + (f"（{gpu_name}）" if (llm.get("gpu") and gpu_name) else ""),
        f"工作线程：并行 {w.get('parallel', '?')} 个文档 × 每任务 {w.get('in_job', 1)} 路 · "
        f"运行 {w.get('running', 0)} · 排队 {w.get('queued', 0)} · 暂停 {w.get('paused', 0)}"
        + (f" · 解析 {w.get('parsing', 0)}" if w.get("parsing") else "")
        + (f" · 待翻译 {w.get('parsed', 0)}" if w.get("parsed") else ""),
        "语言：" + "、".join(f"{k}={v}" for k, v in (meta.get("languages") or {}).items()),
    ]
    for m in modes.get("modes") or []:
        mark = "●" if m.get("id") == modes.get("active") else "○"
        avail = f"已就绪 {m.get('size_gb')}GB" if m.get("available") else f"未下载（{m.get('download_hint') or ''}）"
        lines.append(f"  {mark} {m.get('label')}：{avail}")
    cache = meta.get("cache") or {}
    if cache:
        lines.append(f"缓存：{cache.get('entries', 0)} 条 · {cache.get('db_mb', 0)} MB")
    emit(meta, "\n".join(lines))
    return 0


def cmd_list(args) -> int:
    data = api_json("GET", "/api/jobs")
    data = {**data, "schema_version": SCHEMA_VERSION}
    jobs = data.get("jobs") or []
    if JSON_OUT:
        emit(data)
        return 0
    if not jobs:
        print("（还没有文档）")
        return 0
    w = data.get("workers") or {}
    print(f"工作线程：并行 {w.get('parallel')} 个文档 × 每任务 {w.get('in_job', 1)} 路 · 运行 {w.get('running')} · "
          f"排队 {w.get('queued')} · 暂停 {w.get('paused')}")
    print(f"{'ID':<12} {'状态':<6} {'进度':<10} {'页数':<5} {'语言':<5} 文件")
    for j in jobs:
        prog = f"{j.get('blocks_done', 0)}/{j.get('blocks_total', 0)}"
        st = STATUS_LABEL.get(j.get("status"), j.get("status", ""))
        print(
            f"{j['id']:<12} {st:<6} {prog:<10} {str(j.get('page_count') or '-'):<5} "
            f"{j.get('target_lang', ''):<5} {j.get('filename', '')}"
        )
        if j.get("status") == "error" and j.get("error"):
            print(f"{'':<12} 错误：{j['error']}")
    return 0


def _wait_for(job_id: str, timeout: float | None, quiet: bool = False,
              stop_statuses: set[str] | None = None) -> tuple[str, dict]:
    """Follow job SSE stream until it finishes / pauses / fails / awaits confirm. Returns (status, last_event)."""
    stops = set(stop_statuses or ("done", "error", "paused", "parsed"))
    after = 0
    try:
        snap = api_json("GET", f"/api/jobs/{jid(job_id)}")
        after = int(snap.get("seq") or 0)
        status = snap.get("status")
        if status in stops:
            return status, {}
    except CliError as e:
        raise e

    url = f"{BASE_URL}/api/jobs/{jid(job_id)}/events?after={after}"
    req = urllib.request.Request(url, headers={"Accept": "text/event-stream"})
    deadline = time.time() + timeout if timeout else None
    done = 0
    failed = 0
    started = 0
    last_status = None
    try:
        resp = _OPENER.open(req, timeout=30.0)
    except urllib.error.HTTPError as e:
        raise CliError(f"HTTP {e.code}：无法订阅任务事件")
    except urllib.error.URLError as e:
        raise CliError(f"无法连接本地服务 {BASE_URL}（{e.reason}）")

    with resp:
        while True:
            if deadline is not None and time.time() > deadline:
                return "timeout", {}
            try:
                raw = resp.readline()
            except TimeoutError:
                if deadline is not None and time.time() > deadline:
                    return "timeout", {}
                continue
            except Exception:
                break
            if not raw:
                break
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except Exception:
                continue
            t = ev.get("type")
            if t == "job":
                st = ev.get("status")
                if st != last_status:
                    last_status = st
                    if not quiet:
                        label = STATUS_LABEL.get(st, st or "")
                        print(f"[任务 {job_id}] {label}", file=sys.stderr, flush=True)
                if st in stops:
                    return st, ev
            elif t == "start":
                started += 1
            elif t == "done":
                done += 1
                if not quiet and done % 5 == 0 or (not quiet and done == 1):
                    print(f"[任务 {job_id}] 已译 {done} 段", file=sys.stderr, flush=True)
            elif t == "fail":
                failed += 1
                if not quiet:
                    print(f"[任务 {job_id}] 段落 {ev.get('id')} 失败：{ev.get('error')}",
                          file=sys.stderr, flush=True)
            elif t == "job_done":
                if not quiet:
                    print(f"[任务 {job_id}] 完成：已译 {done} 段，失败 {failed} 段", file=sys.stderr)
                return "done", ev
            elif t == "job_error":
                if not quiet:
                    print(f"[任务 {job_id}] 失败：{ev.get('error')}", file=sys.stderr)
                return "error", ev
            elif t == "job_deleted":
                return "deleted", ev
    try:
        snap = api_json("GET", f"/api/jobs/{jid(job_id)}")
        return snap.get("status", "unknown"), {}
    except CliError:
        return "unknown", {}


def _multipart_pdf(path: Path, target_lang: str) -> tuple[bytes, str]:
    boundary = "----yi" + uuid.uuid4().hex
    buf = io.BytesIO()
    buf.write(f"--{boundary}\r\n".encode())
    buf.write(b'Content-Disposition: form-data; name="target_lang"\r\n\r\n')
    buf.write(target_lang.encode() + b"\r\n")
    buf.write(f"--{boundary}\r\n".encode())
    buf.write(
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        f"Content-Type: application/pdf\r\n\r\n".encode("utf-8")
    )
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            buf.write(chunk)
    buf.write(f"\r\n--{boundary}--\r\n".encode())
    return buf.getvalue(), f"multipart/form-data; boundary={boundary}"


def _exit_for_status(status: str) -> int:
    if status == "done":
        return 0
    if status == "error":
        return 3
    if status == "timeout":
        return 4
    return 2


def _print_job_result(job_id: str, status: str) -> None:
    snap = api_json("GET", f"/api/jobs/{jid(job_id)}")
    done = sum(1 for b in snap.get("blocks", []) if b.get("status") == "done")
    total = len(snap.get("blocks", []))
    model = MODEL_LABEL.get(snap.get("model"), snap.get("model") or "")
    print(f"任务 {job_id}：{STATUS_LABEL.get(status, status)} · 模型 {model} · 已译 {done}/{total} 段")


def _wait_parsed(job_id: str, timeout: float | None, quiet: bool = False) -> str:
    """Wait until background parsing settles at status parsed (or error/deleted)."""
    status, _ev = _wait_for(
        job_id, timeout, quiet=quiet,
        stop_statuses={"parsed", "error", "deleted", "paused", "done"},
    )
    return status


def _upload_one(path: Path, args, collect: list | None = None) -> int:
    data, ctype = _multipart_pdf(path, args.to)
    _st, _hd, body = _http(
        "POST", "/api/jobs", data=data, headers={"Content-Type": ctype}, timeout=600.0
    )
    res = json.loads(body.decode("utf-8"))
    job_id = res["id"]
    model = getattr(args, "model", None)
    quiet = bool(getattr(args, "quiet", False)) or JSON_OUT
    if not model and not args.wait:
        info = {"id": job_id, "filename": path.name, "target_lang": args.to, "status": "parsing"}
        if collect is not None:
            collect.append(info)
        else:
            emit(info, job_id)
        return 0

    if not JSON_OUT:
        print(f"已上传：{path.name} → 任务 {job_id}（译为{LANG_NAMES[args.to]}），后台解析中…",
              file=sys.stderr, flush=True)
    pstatus = _wait_parsed(job_id, args.timeout, quiet=quiet)
    if pstatus != "parsed":
        if JSON_OUT:
            snap = api_json("GET", f"/api/jobs/{jid(job_id)}")
            snap = {**snap, "schema_version": SCHEMA_VERSION}
            if collect is not None:
                collect.append(snap)
            else:
                emit(snap)
        else:
            print(f"任务 {job_id}：{STATUS_LABEL.get(pstatus, pstatus)}", file=sys.stderr)
        return _exit_for_status(pstatus)

    if not model:
        # Parsed only: the user (or an AI agent) confirms the model with `yi translate`.
        snap = api_json("GET", f"/api/jobs/{jid(job_id)}")
        if JSON_OUT:
            snap = {**snap, "schema_version": SCHEMA_VERSION}
            if collect is not None:
                collect.append(snap)
            else:
                emit(snap)
        else:
            blocks = len(snap.get("blocks") or [])
            print(f"解析完成：{snap.get('page_count')} 页 / {blocks} 段，尚未开始翻译。")
            print(f"请确认模型后运行： ./scripts/yi translate {job_id} --model fast|quality")
        return 0

    # Confirm the chosen model and start translating this job.
    try:
        t = api_json("POST", f"/api/jobs/{jid(job_id)}/translate", {"model": model}, timeout=300.0)
    except CliError as e:
        die(f"开始翻译失败：{e}")
    if not args.wait:
        info = {"id": job_id, "filename": path.name, "target_lang": args.to,
                "model": t.get("model", model), "status": t.get("status", "queued")}
        if collect is not None:
            collect.append(info)
        else:
            emit(info, f"已开始翻译任务 {job_id}（模型 {MODEL_LABEL.get(model, model)}）")
        return 0
    status, _ev = _wait_for(job_id, args.timeout, quiet=quiet)
    snap = api_json("GET", f"/api/jobs/{jid(job_id)}")
    if JSON_OUT:
        snap = {**snap, "schema_version": SCHEMA_VERSION}
        if collect is not None:
            collect.append(snap)
        else:
            emit(snap)
    else:
        _print_job_result(job_id, status)
    return _exit_for_status(status)


def cmd_upload(args) -> int:
    path = Path(args.file)
    if not path.exists():
        die(f"找不到文件或目录：{path}")
    if args.to not in LANG_NAMES:
        die(f"不支持的目标语言：{args.to}（可选：{', '.join(LANG_NAMES)}）")
    if path.is_dir():
        files = sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
        if not files:
            die(f"目录中没有 PDF 文件：{path}")
        codes: list[int] = []
        rows: list[dict] = []
        collected: list[dict] = []
        for i, f in enumerate(files):
            if not JSON_OUT and len(files) > 1:
                print(f"[{i + 1}/{len(files)}] {f.name}", file=sys.stderr)
            try:
                code = _upload_one(f, args, collected if JSON_OUT else None)
            except CliError as e:
                print(f"错误：{f.name}：{e}", file=sys.stderr)
                code = 1
            codes.append(code)
            rows.append({"file": str(f), "exit_code": code})
        if JSON_OUT:
            emit({"files": rows, "results": collected, "schema_version": SCHEMA_VERSION})
        return max(codes) if codes else 0
    if not path.is_file():
        die(f"找不到文件：{path}")
    if not path.name.lower().endswith(".pdf"):
        die("目前仅支持 PDF 文件")
    return _upload_one(path, args)


def cmd_show(args) -> int:
    snap = api_json("GET", f"/api/jobs/{jid(args.job_id)}")
    if JSON_OUT:
        emit(snap)
        return 0
    blocks = snap.get("blocks") or []
    done = sum(1 for b in blocks if b.get("status") == "done")
    failed = sum(1 for b in blocks if b.get("status") == "error")
    st = STATUS_LABEL.get(snap.get("status"), snap.get("status"))
    lang = LANG_NAMES.get(snap.get("target_lang"), snap.get("target_lang"))
    print(f"{snap.get('filename')}  [{st}]  {snap.get('page_count') or '?'} 页 · 译为{lang} · "
          f"{done}/{len(blocks)} 段" + (f" · 失败 {failed}" if failed else ""))
    model = MODEL_LABEL.get(snap.get("model"), snap.get("model") or "")
    print(f"id: {snap.get('id')}  ·  模型: {model}  ·  seq: {snap.get('seq')}  ·  "
          f"可继续: {'是' if snap.get('can_resume') else '否'}")
    if snap.get("status") == "parsed":
        print(f"提示：解析已完成，尚未开始翻译。运行 ./scripts/yi translate {snap.get('id')} --model fast|quality")
    elif snap.get("status") == "parsing":
        print("提示：文档仍在后台解析中，解析完成后选择模型并确认开始翻译。")
    stats = snap.get("stats") or {}
    if stats:
        print("统计：" + "  ".join(f"{k}={v}" for k, v in stats.items()))
    if snap.get("error"):
        print("错误：" + str(snap.get("error")))
    if args.blocks:
        for b in blocks:
            dst = b.get("dst") or ("（失败：" + str(b.get("error") or "") + "）" if b.get("status") == "error" else "（未译）")
            tag = "[标题]" if b.get("kind") == "heading" else ""
            print(f"\n{b.get('id')} · 第{b.get('page')}页 · {b.get('status')} {tag}")
            print(f"  原文：{b.get('src', '')}")
            print(f"  译文：{dst}")
    return 0


def cmd_wait(args) -> int:
    status, _ev = _wait_for(args.job_id, args.timeout, quiet=args.quiet or JSON_OUT)
    snap = api_json("GET", f"/api/jobs/{jid(args.job_id)}")
    if JSON_OUT:
        emit(snap)
    else:
        print(f"任务 {args.job_id}：{STATUS_LABEL.get(status, status)}")
    if status == "done":
        return 0
    if status == "error":
        return 3
    if status == "timeout":
        return 4
    return 2


def _parse_glossary_text(text: str) -> list[dict]:
    terms = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^(.+?)\s*(?:=>|->|=|\t)\s*(.+)$", s)
        if m and m.group(1).strip() and m.group(2).strip():
            terms.append({"source": m.group(1).strip(), "target": m.group(2).strip()})
    return terms


def _export_text(snap: dict, fmt: str) -> str:
    blocks = snap.get("blocks") or []
    by_page: dict[int, list[dict]] = {}
    for b in blocks:
        by_page.setdefault(int(b.get("page", 0)), []).append(b)
    for lst in by_page.values():
        lst.sort(key=lambda b: b.get("id", ""))
    pages = [int(p.get("no", 0)) for p in snap.get("pages") or []]
    if not pages:
        pages = sorted(by_page)

    if fmt == "json":
        out = {
            "id": snap.get("id"),
            "filename": snap.get("filename"),
            "target_lang": snap.get("target_lang"),
            "status": snap.get("status"),
            "page_count": snap.get("page_count"),
            "stats": snap.get("stats"),
            "blocks": [
                {
                    "id": b.get("id"),
                    "page": b.get("page"),
                    "kind": b.get("kind"),
                    "src": b.get("src"),
                    "dst": b.get("dst"),
                    "status": b.get("status"),
                }
                for b in blocks
            ],
        }
        return json.dumps(out, ensure_ascii=False, indent=2)

    lines: list[str] = []
    if fmt == "txt":
        for no in pages:
            lines.append(f"--- 第 {no} 页 ---")
            for b in by_page.get(no, []):
                lines.append(b.get("dst") or b.get("src", ""))
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    bilingual = fmt == "bilingual"
    lines = [f"# {snap.get('filename', 'document')}", ""]
    lines.append(f"- 目标语言：{LANG_NAMES.get(snap.get('target_lang'), snap.get('target_lang'))}")
    lines.append(f"- 状态：{STATUS_LABEL.get(snap.get('status'), snap.get('status'))}")
    lines.append("")
    for no in pages:
        lines.append(f"## 第 {no} 页")
        lines.append("")
        for b in by_page.get(no, []):
            dst = b.get("dst", "")
            if bilingual:
                lines.append("**原文**")
                lines.append("")
                lines.append(b.get("src", ""))
                lines.append("")
                lines.append("**译文**")
                lines.append("")
                lines.append(dst or "（未翻译）")
                lines.append("")
            elif b.get("kind") == "heading":
                lines.append(f"### {dst or b.get('src', '')}")
                lines.append("")
            else:
                lines.append(dst or "（未翻译）")
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def cmd_export(args) -> int:
    snap = api_json("GET", f"/api/jobs/{jid(args.job_id)}")
    if args.format == "json":
        text = _export_text(snap, "json")
    elif args.format == "md":
        text = _export_text(snap, "md" if not args.bilingual else "bilingual")
    elif args.format == "txt":
        text = _export_text(snap, "txt")
    else:
        die(f"不支持的格式：{args.format}（可选 md、bilingual、txt、json）")
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        if JSON_OUT:
            emit({"ok": True, "path": str(Path(args.out).resolve()), "bytes": len(text.encode())})
        else:
            print(f"已写入 {args.out}")
    else:
        sys.stdout.write(text)
    return 0


def cmd_simple_action(action: str):
    def run(args) -> int:
        path = f"/api/jobs/{jid(args.job_id)}/{action}"
        res = api_json("POST", path)
        emit(res, {"pause": "已暂停", "resume": "已继续"}.get(action, "完成"))
        return 0
    return run


def cmd_translate(args) -> int:
    """Confirm a parsed job (choose model) and start translating."""
    payload = {}
    if args.model:
        payload["model"] = args.model
    res = api_json("POST", f"/api/jobs/{jid(args.job_id)}/translate", payload, timeout=300.0)
    if not args.wait:
        model = res.get("model", args.model or "")
        emit({**res, "id": args.job_id, "schema_version": SCHEMA_VERSION},
             f"已开始翻译任务 {args.job_id}（模型 {MODEL_LABEL.get(model, model)}）")
        return 0
    status, _ev = _wait_for(args.job_id, args.timeout, quiet=args.quiet or JSON_OUT)
    snap = api_json("GET", f"/api/jobs/{jid(args.job_id)}")
    if JSON_OUT:
        emit({**snap, "schema_version": SCHEMA_VERSION})
    else:
        _print_job_result(args.job_id, status)
    return _exit_for_status(status)


def cmd_retranslate(args) -> int:
    """Re-translate the whole document (optionally with another model), overwriting old output."""
    if not args.yes:
        if not sys.stdin.isatty():
            die("重新翻译会覆盖现有译文；非交互环境请加 --yes 确认")
        cur = MODEL_LABEL.get(args.model, args.model or "当前模型")
        ans = input(f"确认用「{cur}」重新翻译任务 {args.job_id} 的全部段落？现有译文将被覆盖 [y/N] ")
        if ans.strip().lower() not in ("y", "yes"):
            print("已取消")
            return 1
    payload = {"force": True}
    if args.model:
        payload["model"] = args.model
    res = api_json("POST", f"/api/jobs/{jid(args.job_id)}/retranslate", payload, timeout=300.0)
    if not args.wait:
        model = res.get("model", args.model or "")
        emit({**res, "id": args.job_id, "schema_version": SCHEMA_VERSION},
             f"已开始重新翻译任务 {args.job_id}（模型 {MODEL_LABEL.get(model, model)}）")
        return 0
    status, _ev = _wait_for(args.job_id, args.timeout, quiet=args.quiet or JSON_OUT)
    snap = api_json("GET", f"/api/jobs/{jid(args.job_id)}")
    if JSON_OUT:
        emit({**snap, "schema_version": SCHEMA_VERSION})
    else:
        _print_job_result(args.job_id, status)
    return _exit_for_status(status)


def cmd_retry(args) -> int:
    res = api_json(
        "POST",
        f"/api/jobs/{jid(args.job_id)}/blocks/{jid(args.block_id)}/retranslate",
    )
    emit(res, f"已重新提交段落 {args.block_id}")
    return 0


def cmd_delete(args) -> int:
    if not args.yes:
        if not sys.stdin.isatty():
            die("删除不可恢复；非交互环境请加 --yes 确认")
        ans = input(f"确认删除任务 {args.job_id}（原文、页面图像、译文都会被删除）？[y/N] ")
        if ans.strip().lower() not in ("y", "yes"):
            print("已取消")
            return 1
    res = api_json("DELETE", f"/api/jobs/{jid(args.job_id)}")
    emit(res, f"已删除任务 {args.job_id}")
    return 0


def cmd_archive(args) -> int:
    q = "?light=1" if args.light else ""
    _st, headers, body = _http("GET", f"/api/jobs/{jid(args.job_id)}/archive{q}", timeout=300.0)
    fname = f"{args.job_id}.zip"
    cd = ""
    for k, v in headers.items():
        if k.lower() == "content-disposition":
            cd = v
    m = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", cd)
    if m:
        fname = urllib.parse.unquote(m.group(1).strip().strip('"'))
    elif args.job_id:
        m2 = re.search(r'filename="([^"]+)"', cd)
        if m2:
            fname = m2.group(1)
    out = Path(args.output).expanduser() if args.output else Path.cwd() / fname
    if out.is_dir():
        out = out / fname
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(body)
    if JSON_OUT:
        emit({"ok": True, "path": str(out.resolve()), "bytes": len(body)})
    else:
        print(str(out.resolve()))
    return 0


def cmd_glossary(args) -> int:
    sub = args.gsub or "list"
    data = api_json("GET", "/api/glossary")
    terms = data.get("terms") or []
    if sub == "list":
        if JSON_OUT:
            emit(data)
        else:
            for t in terms:
                print(f"{t.get('source')} => {t.get('target')}")
            if not terms:
                print("（术语表为空）")
        return 0
    if sub == "export":
        text = "".join(f"{t.get('source')} => {t.get('target')}\n" for t in terms)
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8")
            emit({"ok": True, "path": str(Path(args.output).resolve()), "terms": len(terms)},
                 f"已导出 {len(terms)} 条术语到 {args.output}")
        elif JSON_OUT:
            emit({"terms": terms, "schema_version": SCHEMA_VERSION})
        else:
            sys.stdout.write(text)
        return 0
    if sub == "set":
        if args.text == "-":
            text = sys.stdin.read()
        else:
            p = Path(args.text)
            if not p.is_file():
                die(f"找不到术语表文件：{p}")
            text = p.read_text(encoding="utf-8")
        new_terms = _parse_glossary_text(text)
    elif sub == "add":
        if not args.source or not args.target:
            die("用法：yi glossary add 原文 译名")
        new_terms = [t for t in terms if t.get("source") != args.source]
        new_terms.append({"source": args.source, "target": args.target})
    elif sub == "remove":
        if not args.source:
            die("用法：yi glossary remove 原文")
        new_terms = [t for t in terms if t.get("source") != args.source]
    else:
        die(f"未知子命令：{sub}")
        return 1
    saved = api_json("POST", "/api/glossary", {"terms": new_terms})
    saved_terms = saved.get("terms") or []
    emit(saved, f"术语表已保存（{len(saved_terms)} 条），对新上传的文档生效")
    return 0


def cmd_doctor(args) -> int:
    """本地自检：后端/模型/翻译服务/缓存/高质量模型是否就绪。"""
    problems: list[str] = []
    info: dict = {"url": BASE_URL, "schema_version": SCHEMA_VERSION}
    try:
        meta = api_json("GET", "/api/meta", timeout=4.0)
    except CliError as e:
        info["backend"] = {"ok": False, "error": str(e)}
        problems.append(str(e))
        if JSON_OUT:
            emit({"ok": False, "problems": problems, **info})
        else:
            for line in doctor_lines(info):
                print(line)
        return 1
    info["backend"] = {"ok": True}
    llm = meta.get("llm") or {}
    w = meta.get("workers") or {}
    modes = meta.get("model_modes") or {}
    running = bool(llm.get("running"))
    info["llm"] = llm
    info["workers"] = w
    info["model_modes"] = modes
    info["cache"] = meta.get("cache") or {}
    if not running:
        problems.append("翻译服务（llama-server）未就绪；查看 data/llama-server.log，或等待预热完成")
    q = next((m for m in modes.get("modes") or [] if m.get("id") == "quality"), None)
    if not q or not q.get("available"):
        info["quality_download"] = "./scripts/download_model.sh"
    info["ok"] = not problems
    info["problems"] = problems
    if JSON_OUT:
        emit(info)
    else:
        for line in doctor_lines(info):
            print(line)
    return 0 if not problems else 1


def doctor_lines(info: dict) -> list[str]:
    lines = ["译阅自检 doctor", f"后端：{info.get('url')}"]
    backend = info.get("backend") or {}
    if not backend.get("ok"):
        lines.append(f"  ✗ 无法连接：{backend.get('error')}")
        lines.append("  提示：在项目目录运行 ./scripts/start.sh")
        return lines
    lines.append("  ✓ 后端 API 可达")
    llm = info.get("llm") or {}
    if llm:
        dev = ("GPU 加速：" + str(llm.get("gpu_name") or "")) if llm.get("gpu") else "CPU 推理"
        lines.append(
            f"翻译服务：{'✓ 运行中' if llm.get('running') else '✗ 未就绪'} · {dev} · "
            f"上下文 {llm.get('ctx')}（每槽 {llm.get('slot_ctx')}）· "
            f"并行 {llm.get('parallel')} 文档 × 每任务 {llm.get('in_job', 1)} 路"
        )
    modes = info.get("model_modes") or {}
    for m in modes.get("modes") or []:
        mark = "●" if m.get("id") == modes.get("active") else "○"
        if m.get("available"):
            lines.append(f"  {mark} {m.get('label')}：✓ 已就绪（{m.get('size_gb')}GB，{m.get('model')}）")
        else:
            lines.append(f"  {mark} {m.get('label')}：✗ 未下载（{m.get('download_hint') or '请配置路径'}）")
    cache = info.get("cache") or {}
    if cache:
        lines.append(
            f"缓存：{cache.get('entries', 0)} 条 · {cache.get('db_mb', 0)} MB · "
            f"模型 {', '.join(cache.get('models') or []) or '（空）'} · prompt {cache.get('prompt_version')}"
        )
    for p in info.get("problems") or []:
        lines.append(f"问题：{p}")
    if info.get("quality_download"):
        lines.append(f"提示：运行 {info['quality_download']} 可下载 Hy-MT3-7B 高质量模型（约 5.2GB），之后在界面或 `./scripts/yi model set quality` 切换。")
    lines.append("结论：✓ 一切就绪" if info.get("ok") else "结论：✗ 存在问题（见上）")
    return lines


def cmd_cache(args) -> int:
    sub = args.csub or "stats"
    if sub == "stats":
        data = api_json("GET", "/api/cache")
        data = {**data, "schema_version": SCHEMA_VERSION}
        if JSON_OUT:
            emit(data)
        else:
            print(f"缓存条目：{data.get('entries', 0)} 条 · 数据库 {data.get('db_mb', 0)} MB")
            print(f"涉及模型：{', '.join(data.get('models') or []) or '（空）'} · prompt 版本 {data.get('prompt_version')}")
            old = data.get("oldest")
            if old:
                print("最早条目：" + time.strftime("%Y-%m-%d %H:%M", time.localtime(float(old))))
        return 0
    if sub == "prune":
        if args.days is None:
            die("用法：yi cache prune --days N（删除 N 天前的缓存）")
        data = api_json("POST", "/api/cache/prune", {"older_than_days": float(args.days)})
        emit(data, f"已清理 {data.get('removed', 0)} 条（保留 {data.get('entries', 0)} 条）")
        return 0
    if sub == "clear":
        if not args.yes:
            die("清空全部缓存不可恢复；请加 --yes 确认")
        data = api_json("DELETE", "/api/cache")
        emit(data, f"已清空缓存（删除 {data.get('removed', 0)} 条）")
        return 0
    die(f"未知子命令：{sub}（可选 stats / prune / clear）")
    return 1


def cmd_model(args) -> int:
    sub = args.msub or "show"
    if sub == "show":
        data = api_json("GET", "/api/model")
        data = {**data, "schema_version": SCHEMA_VERSION}
        if JSON_OUT:
            emit(data)
        else:
            print(f"当前档位：{data.get('active_label')}（{data.get('model')}）")
            for m in data.get("modes") or []:
                mark = "●" if m.get("id") == data.get("active") else "○"
                if m.get("available"):
                    print(f"  {mark} {m.get('label')}：已就绪 {m.get('size_gb')}GB  {m.get('path')}")
                else:
                    print(f"  {mark} {m.get('label')}：未下载  {m.get('download_hint') or ''}")
        return 0
    if sub == "set":
        data = api_json("POST", "/api/model", {"mode": args.mode}, timeout=240.0)
        emit(data, f"已切换为 {data.get('active_label')}（对之后翻译的段落生效）")
        return 0
    if sub == "reload":
        data = api_json("POST", "/api/models/reload", {}, timeout=60.0)
        models = (data.get("models") or {}).get("modes") or []
        avail = sum(1 for m in models if m.get("available"))
        emit(data, f"已重新扫描本地模型：共发现 {len(models)} 个条目，可用 {avail} 个")
        return 0
    die(f"未知子命令：{sub}（可选 show / set / reload）")
    return 1


def cmd_layout(args) -> int:
    data = api_json("POST", f"/api/jobs/{jid(args.job_id)}/layout", timeout=120.0)
    blocks = data.get("blocks") or {}
    if JSON_OUT:
        emit({"job": args.job_id, "count": len(blocks), "blocks": blocks, "schema_version": SCHEMA_VERSION})
    else:
        print(f"任务 {args.job_id}：{len(blocks)} 段有定位坐标")
    return 0


# ------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="yi",
        description="译阅 CLI：本地 PDF 文献翻译工具的命令行接口（可用于脚本与 AI 调用）",
    )
    p.add_argument("--url", default=None, help="服务地址，默认 env YI_URL 或 http://127.0.0.1:8000")
    p.add_argument("--json", action="store_true", help="以 JSON 输出，便于程序/AI 解析")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=argparse.SUPPRESS,
                        help="服务地址，默认 env YI_URL 或 http://127.0.0.1:8000")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="以 JSON 输出，便于程序/AI 解析")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("status", help="查看服务、设备与工作线程状态", parents=[common])
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("list", aliases=["ls"], help="列出最近文档任务", parents=[common])
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("upload", help="上传 PDF（先后台解析；可加 --model 直接确认并开始翻译）", parents=[common])
    sp.add_argument("file", help="PDF 文件路径（也支持目录批量上传）")
    sp.add_argument("--to", default="zh", help="目标语言（zh/en/ja/ko/de/fr），默认 zh")
    sp.add_argument("--model", default=None,
                    help="翻译模型（fast / quality / 自定义模型 ID）；不给则解析后等待 yi translate 确认")
    sp.add_argument("--wait", action="store_true",
                    help="等待：不给 --model 时等到解析完成；给了 --model 时等到翻译结束")
    sp.add_argument("--timeout", type=float, default=None, help="配合 --wait，最长等待秒数")
    sp.add_argument("--quiet", action="store_true", help="不打印进度")
    sp.set_defaults(func=cmd_upload)

    sp = sub.add_parser("translate", help="确认解析完成的任务：选择模型并开始翻译", parents=[common])
    sp.add_argument("job_id")
    sp.add_argument("--model", default=None,
                    help="翻译模型（fast / quality / 自定义模型 ID）；默认沿用任务当前模型")
    sp.add_argument("--wait", action="store_true", help="等待翻译结束并跟随进度")
    sp.add_argument("--timeout", type=float, default=None, help="配合 --wait，最长等待秒数")
    sp.add_argument("--quiet", action="store_true", help="不打印进度")
    sp.set_defaults(func=cmd_translate)

    sp = sub.add_parser("retranslate", help="重新翻译整篇文档（可换模型，覆盖现有译文）", parents=[common])
    sp.add_argument("job_id")
    sp.add_argument("--model", default=None,
                    help="重新翻译使用的模型（fast / quality / 自定义模型 ID）；默认沿用任务当前模型")
    sp.add_argument("--yes", "-y", action="store_true", help="跳过确认（非交互环境必须加）")
    sp.add_argument("--wait", action="store_true", help="等待翻译结束并跟随进度")
    sp.add_argument("--timeout", type=float, default=None, help="配合 --wait，最长等待秒数")
    sp.add_argument("--quiet", action="store_true", help="不打印进度")
    sp.set_defaults(func=cmd_retranslate)

    sp = sub.add_parser("show", help="查看任务详情", parents=[common])
    sp.add_argument("job_id")
    sp.add_argument("--blocks", action="store_true", help="打印每段原文与译文")
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("wait", aliases=["watch"], help="等待任务结束并跟随进度", parents=[common])
    sp.add_argument("job_id")
    sp.add_argument("--timeout", type=float, default=None, help="最长等待秒数")
    sp.add_argument("--quiet", action="store_true", help="不打印进度")
    sp.set_defaults(func=cmd_wait)

    sp = sub.add_parser("export", help="导出译文内容到标准输出或文件", parents=[common])
    sp.add_argument("job_id")
    sp.add_argument("--format", default="md", choices=["md", "bilingual", "txt", "json"],
                    help="导出格式（默认 md；bilingual 为中英对照）")
    sp.add_argument("--bilingual", action="store_true", help="同 --format bilingual")
    sp.add_argument("-o", "--out", default=None, help="写入文件而不是打印到标准输出")
    sp.set_defaults(func=cmd_export)

    for action, helptext in (("pause", "暂停任务（释放工作线程）"), ("resume", "继续已暂停/出错的任务")):
        sp = sub.add_parser(action, help=helptext, parents=[common])
        sp.add_argument("job_id")
        sp.set_defaults(func=cmd_simple_action(action))

    sp = sub.add_parser("delete", aliases=["rm"], help="删除任务及其文件（不可恢复）", parents=[common])
    sp.add_argument("job_id")
    sp.add_argument("--yes", "-y", action="store_true", help="跳过确认")
    sp.set_defaults(func=cmd_delete)

    sp = sub.add_parser("retry", help="重新翻译某个失败/指定段落", parents=[common])
    sp.add_argument("job_id")
    sp.add_argument("block_id")
    sp.set_defaults(func=cmd_retry)

    sp = sub.add_parser("archive", help="下载 ZIP 归档（双语 HTML、Markdown、原文、页面图）", parents=[common])
    sp.add_argument("job_id")
    sp.add_argument("-o", "--output", default=None, help="保存路径（默认当前目录）")
    sp.add_argument("--light", action="store_true", help="轻量归档：不含页面图像（体积小很多）")
    sp.set_defaults(func=cmd_archive)

    sp = sub.add_parser("glossary", help="术语表：list / set / add / remove", parents=[common])
    gsub = sp.add_subparsers(dest="gsub")
    g1 = gsub.add_parser("list", help="列出术语", parents=[common])
    g1.set_defaults(func=cmd_glossary, gsub="list")
    g2 = gsub.add_parser("set", help="用文件（每行 source => target）覆盖术语表，- 表示标准输入", parents=[common])
    g2.add_argument("text")
    g2.set_defaults(func=cmd_glossary, gsub="set")
    g3 = gsub.add_parser("add", help="新增或更新一条术语", parents=[common])
    g3.add_argument("source")
    g3.add_argument("target")
    g3.set_defaults(func=cmd_glossary, gsub="add")
    g4 = gsub.add_parser("remove", help="删除一条术语（按原文）", parents=[common])
    g4.add_argument("source")
    g4.set_defaults(func=cmd_glossary, gsub="remove")
    g5 = gsub.add_parser("export", help="导出术语表（source => target 每行一条）", parents=[common])
    g5.add_argument("-o", "--output", default=None, help="写入文件（默认标准输出）")
    g5.set_defaults(func=cmd_glossary, gsub="export")
    sp.set_defaults(func=cmd_glossary, gsub=None)

    sp = sub.add_parser("doctor", help="自检：后端、翻译服务、模型档位、缓存与高质量模型", parents=[common])
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("cache", help="翻译缓存：stats / prune / clear", parents=[common])
    csub = sp.add_subparsers(dest="csub")
    c1 = csub.add_parser("stats", help="缓存统计", parents=[common])
    c1.set_defaults(func=cmd_cache, csub="stats")
    c2 = csub.add_parser("prune", help="删除 N 天前的缓存", parents=[common])
    c2.add_argument("--days", type=float, required=True)
    c2.set_defaults(func=cmd_cache, csub="prune")
    c3 = csub.add_parser("clear", help="清空全部缓存（需 --yes）", parents=[common])
    c3.add_argument("--yes", "-y", action="store_true")
    c3.set_defaults(func=cmd_cache, csub="clear")
    sp.set_defaults(func=cmd_cache, csub=None)

    sp = sub.add_parser("model", help="模型档位：show / set <id> / reload", parents=[common])
    msub = sp.add_subparsers(dest="msub")
    m1 = msub.add_parser("show", help="查看可用模型档位", parents=[common])
    m1.set_defaults(func=cmd_model, msub="show")
    m2 = msub.add_parser("set", help="切换档位（会重启本地翻译服务）", parents=[common])
    m2.add_argument("mode", help="模型 ID（fast / quality / 自定义模型 ID）")
    m2.set_defaults(func=cmd_model, msub="set")
    m3 = msub.add_parser("reload", help="重新扫描 models/ 目录与 config.json 中的模型", parents=[common])
    m3.set_defaults(func=cmd_model, msub="reload")
    sp.set_defaults(func=cmd_model, msub=None)

    sp = sub.add_parser("layout", help="为旧任务补齐段落定位坐标（原文↔译文映射）", parents=[common])
    sp.add_argument("job_id")
    sp.set_defaults(func=cmd_layout)

    return p


def main(argv: list[str] | None = None) -> int:
    global BASE_URL, JSON_OUT
    args = build_parser().parse_args(argv)
    if args.url:
        BASE_URL = args.url.rstrip("/")
    JSON_OUT = bool(args.json)
    try:
        return int(args.func(args) or 0)
    except CliError as e:
        die(str(e))
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())

