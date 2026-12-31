"""Local LLM management: llama-server lifecycle, streaming translation, glossary and cache.

Supports two interchangeable model tiers on the same port:
  fast    -> Hy-MT3-1.8B (default, low VRAM)
  quality -> Hy-MT3-7B (optional; `yi model install quality` fetches it when missing)
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import time
from pathlib import Path

import httpx

from yi.domain import engine_manager
from yi.infra.paths import APP_ROOT, DATA, engine_binary, load_config, model_root
from yi.infra.platform_support import FileLock, external_popen, nvidia_smi_command
from yi.infra.storage import CacheStore

BASE = APP_ROOT
DATA.mkdir(parents=True, exist_ok=True)

LLAMA_URL = os.environ.get("LLAMA_URL", "http://127.0.0.1:8081").rstrip("/")
LLAMA_BIN = engine_binary()


# ------------------------------------------------------------------------- config


def _load_config() -> dict:
    return load_config()


CFG = _load_config()


def _cfg(*keys, default=None):
    cur = CFG
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur


def _cfg_int(*keys, default: int = 0) -> int:
    v = _cfg(*keys)
    if isinstance(v, bool):
        return default
    if isinstance(v, int):
        return v
    try:
        return int(str(v).strip())
    except Exception:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except Exception:
        return default


PARALLEL = max(1, min(4, _env_int("DOC_TRANSLATOR_PARALLEL", _cfg_int("parallel", default=2))))  # concurrent jobs
IN_JOB = max(1, min(4, _env_int("DOC_TRANSLATOR_IN_JOB", _cfg_int("in_job", default=PARALLEL))))  # in-flight blocks per job
LLAMA_PARALLEL = max(1, _env_int("LLAMA_PARALLEL", _cfg_int("server_slots", default=PARALLEL)))
MAX_INFLIGHT_REQUESTS = max(1, _env_int("DOC_TRANSLATOR_REQUESTS", _cfg_int("max_inflight_requests", default=LLAMA_PARALLEL)))
PARSE_WORKERS = max(1, _cfg_int("parse_workers", default=1))
LLAMA_THREADS = _env_int("LLAMA_THREADS", _cfg_int("llama_threads", default=8))
LLAMA_CTX = 4096  # recalculated per model mode in _apply_mode()

_BUILTIN_SPECS: dict[str, dict] = {
    "fast": {
        "label": "标准 · Hy-MT3 1.8B",
        "short": "Hy-MT3 1.8B",
        "env": "DOC_TRANSLATOR_MODEL",
        "cfg": "fast",
        "dir": "translation/hy-mt3-1.8b",
        "pattern": "Hy-MT3-1.8B-*.gguf",
        "candidates": [],
        "max_ctx": 8192,
        "description": "Hy-MT3 1.8B · 显存占用小、速度快，适合大多数文献",
    },
    "quality": {
        "label": "高质量 · Hy-MT3 7B",
        "short": "Hy-MT3 7B",
        "env": "DOC_TRANSLATOR_QUALITY_MODEL",
        "cfg": "quality",
        "dir": "translation/hy-mt3-7b",
        "pattern": "Hy-MT3-7B-*.gguf",
        "candidates": [],
        "max_ctx": 8192,
        "description": "Hy-MT3 7B · 译文更准确，占用约 5.2GB 显存/内存，速度较慢",
    },
}


def _slugify_model_id(name: str, used: set[str]) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", (name or "").lower()).strip(".-_")
    if not slug:
        slug = "custom-model"
    base = slug[:56]
    candidate = base
    n = 2
    while candidate in used:
        candidate = f"{base}-{n}"
        n += 1
    return candidate


def _resolve_cfg_model_path(raw_path: str) -> Path:
    raw = Path(raw_path).expanduser()
    if raw.is_absolute():
        return raw
    for base in (model_root(), APP_ROOT):
        candidate = (base / raw).resolve()
        if candidate.is_file():
            return candidate
    return (model_root() / raw).resolve()


def _resolve_builtin_path(mode: str) -> str:
    spec = _BUILTIN_SPECS[mode]
    env = os.environ.get(spec["env"])
    if env:
        return env
    cfgp = _cfg("models", spec["cfg"])
    if isinstance(cfgp, dict):
        cfgp = cfgp.get("path")
    if isinstance(cfgp, str) and cfgp.strip():
        resolved = _resolve_cfg_model_path(cfgp.strip())
        # A config copied from another machine may keep stale absolute paths; fall back to local/bundled locations.
        if resolved.is_file():
            return str(resolved)
    packaged = sorted((model_root() / spec["dir"]).glob(spec["pattern"]))
    if packaged:
        return str(packaged[0])
    for c in spec["candidates"]:
        if Path(c).exists():
            return c
    return str(model_root() / spec["dir"] / ("Hy-MT3-1.8B-Q8_0.gguf" if mode == "fast" else "Hy-MT3-7B-Q4_K_M.gguf"))


def _all_model_specs() -> dict[str, dict]:
    specs: dict[str, dict] = {}
    seen_paths: set[Path] = set()

    for mid, base in _BUILTIN_SPECS.items():
        path = _resolve_builtin_path(mid)
        p = Path(path)
        spec = dict(base)
        spec["path"] = path
        spec["source"] = "builtin"
        spec["custom"] = False
        spec["strip_think"] = True
        if p.is_file():
            try:
                seen_paths.add(p.resolve())
            except OSError:
                pass
            if "hy-mt" not in p.stem.lower():
                prefix = "标准" if mid == "fast" else "高质量"
                spec["label"] = f"{prefix} · {p.stem}"
                spec["short"] = p.stem[:28]
                spec["description"] = f"{p.stem} · 本地 GGUF 模型"
        specs[mid] = spec

    cfg_models = _cfg("models")
    if isinstance(cfg_models, dict):
        for mid, raw_entry in cfg_models.items():
            if mid in _BUILTIN_SPECS:
                continue
            mid_s = str(mid).strip()
            if not mid_s:
                continue
            if isinstance(raw_entry, str):
                raw_path = raw_entry.strip()
                meta: dict = {}
            elif isinstance(raw_entry, dict):
                raw_path = str(raw_entry.get("path") or "").strip()
                meta = raw_entry
            else:
                continue
            if not raw_path:
                continue
            p = _resolve_cfg_model_path(raw_path)
            if p.is_file():
                try:
                    seen_paths.add(p.resolve())
                except OSError:
                    pass
            try:
                max_ctx = max(512, int(meta.get("max_ctx") or 8192))
            except (TypeError, ValueError):
                max_ctx = 8192
            specs[mid_s] = {
                "label": str(meta.get("label") or p.stem),
                "short": str(meta.get("short") or p.stem[:28]),
                "path": str(p),
                "max_ctx": max_ctx,
                "strip_think": bool(meta.get("strip_think", True)),
                "description": str(meta.get("description") or f"{p.stem} · 配置注册的本地 GGUF 模型"),
                "source": "config",
                "custom": True,
            }

    root = model_root()
    if root.is_dir():
        try:
            found = sorted(
                (p for p in root.rglob("*.gguf") if p.is_file()),
                key=lambda x: str(x.relative_to(root)),
            )
        except OSError:
            found = []
        for p in found:
            try:
                rp = p.resolve()
            except OSError:
                continue
            if rp in seen_paths:
                continue
            seen_paths.add(rp)
            mid = _slugify_model_id(p.stem, set(specs.keys()))
            specs[mid] = {
                "label": p.stem,
                "short": p.stem[:28],
                "path": str(rp),
                "max_ctx": 8192,
                "strip_think": True,
                "description": "本地热插拔 GGUF 模型",
                "source": "auto",
                "custom": True,
            }

    return specs


def _resolve_model_path(mode: str) -> str:
    if mode in _BUILTIN_SPECS:
        return _resolve_builtin_path(mode)
    specs = _all_model_specs()
    if mode in specs:
        return specs[mode]["path"]
    return _resolve_builtin_path("fast")


SETTINGS_PATH = DATA / "settings.json"


def _read_settings() -> dict:
    try:
        d = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_settings(data: dict) -> None:
    try:
        tmp = SETTINGS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_PATH)
    except Exception:
        pass


def _initial_mode() -> str:
    mode = _read_settings().get("mode")
    if mode and mode in _all_model_specs() and Path(_resolve_model_path(mode)).exists():
        return mode
    return "fast"


def _ctx_for_mode(mode: str) -> int:
    raw_env = os.environ.get("LLAMA_CTX")
    if raw_env:
        try:
            return max(512, int(raw_env))
        except Exception:
            pass
    cfgc = _cfg_int("ctx", default=0)
    raw = cfgc if cfgc > 0 else max(4096, 3072 * LLAMA_PARALLEL)
    spec = _all_model_specs().get(mode) or _BUILTIN_SPECS["fast"]
    return min(raw, int(spec.get("max_ctx") or 8192))


ACTIVE_MODE = "fast"
MODEL_PATH = ""
MODEL_ID = ""
_slot_ctx = 0
MODEL_MODES: tuple[str, ...] = tuple(_BUILTIN_SPECS.keys())


def _apply_mode(mode: str) -> None:
    global ACTIVE_MODE, MODEL_PATH, MODEL_ID, LLAMA_CTX, _slot_ctx, MODEL_MODES
    specs = _all_model_specs()
    MODEL_MODES = tuple(specs.keys())
    if mode not in specs:
        mode = "fast"
    ACTIVE_MODE = mode
    MODEL_PATH = specs[mode]["path"] if mode in specs else _resolve_model_path(mode)
    MODEL_ID = Path(MODEL_PATH).stem
    LLAMA_CTX = _ctx_for_mode(mode)
    _slot_ctx = 0


_apply_mode(_initial_mode())


def set_active_mode(mode: str, persist: bool = True) -> None:
    _apply_mode(mode)
    if persist:
        st = _read_settings()
        st["mode"] = ACTIVE_MODE
        _write_settings(st)


def active_mode() -> str:
    return ACTIVE_MODE


def model_modes() -> tuple[str, ...]:
    global MODEL_MODES
    MODEL_MODES = tuple(_all_model_specs().keys())
    return MODEL_MODES


def refresh_models() -> dict:
    """Reload config.json and rescan model_root() for newly added/removed GGUF models."""
    global CFG, MODEL_MODES, ACTIVE_MODE
    CFG = _load_config()
    specs = _all_model_specs()
    MODEL_MODES = tuple(specs.keys())
    if ACTIVE_MODE not in specs:
        ACTIVE_MODE = "fast"
    return model_modes_info()


def mode_exists(mode: str) -> bool:
    return mode in _all_model_specs()


def mode_label(mode: str) -> str:
    spec = _all_model_specs().get(mode)
    return spec["label"] if spec else str(mode)


def model_id_for_mode(mode: str) -> str:
    if not mode_exists(mode):
        return MODEL_ID
    stem = Path(_resolve_model_path(mode)).stem
    revision = _cfg("model_revisions", mode)
    return stem + "@" + revision[:16] if revision else stem


def mode_missing_message(mode: str) -> str:
    if mode == "quality":
        return "高质量模型尚未下载：请在项目目录运行 yi model install quality（约 5.2GB），完成后再选择该模型"
    if mode == "fast":
        return "标准模型文件缺失：请检查 config.json 的 models.fast 配置或重新放置 Hy-MT3-1.8B 模型文件"
    return f"模型 {mode} 文件缺失：请检查 config.json 的 models.{mode} 配置，或将 GGUF 放入 models/ 目录后刷新"


def model_available(mode: str) -> bool:
    specs = _all_model_specs()
    return mode in specs and Path(specs[mode]["path"]).exists()


def model_modes_info() -> dict:
    specs = _all_model_specs()
    global MODEL_MODES
    MODEL_MODES = tuple(specs.keys())
    modes = []
    for mid, spec in specs.items():
        path = spec["path"]
        p = Path(path)
        avail = p.exists()
        entry = {
            "id": mid,
            "label": spec["label"],
            "short": spec["short"],
            "model": p.stem,
            "path": path,
            "available": avail,
            "size_gb": round(p.stat().st_size / 1e9, 2) if avail else None,
            "download_hint": None,
            "custom": bool(spec.get("custom")),
            "source": spec.get("source", "builtin"),
            "description": spec.get("description", ""),
        }
        if not avail and mid in _BUILTIN_SPECS:
            entry["download_hint"] = "yi model install quality" if mid == "quality" else "yi model install fast"
        modes.append(entry)
    active_spec = specs.get(ACTIVE_MODE) or _BUILTIN_SPECS["fast"]
    return {
        "active": ACTIVE_MODE,
        "active_label": active_spec["label"],
        "active_short": active_spec["short"],
        "modes": modes,
    }


def startup_summary() -> str:
    usable, name = probe_gpu()
    mode = desired_mode()
    if mode == "gpu":
        dev = f"计算设备：{name or 'NVIDIA GPU'}（CUDA 加速）" if usable else "计算设备：CPU 回退（已指定 GPU，但未检测到可用 CUDA 设备）"
    elif usable:
        dev = f"计算设备：CPU（DOC_TRANSLATOR_DEVICE=cpu；已检测到 {name}）"
    else:
        dev = "计算设备：CPU（未检测到可用 CUDA 设备，或 nvidia-smi 不可用）"
    specs = _all_model_specs()
    spec = specs.get(ACTIVE_MODE) or _BUILTIN_SPECS["fast"]
    q_ok = model_available("quality")
    custom_n = sum(1 for s in specs.values() if s.get("custom"))
    lines = [
        dev,
        f"翻译模型：{spec['label']}（{MODEL_ID}，上下文 {LLAMA_CTX} / {LLAMA_PARALLEL} 槽 ≈ {LLAMA_CTX // max(1, LLAMA_PARALLEL)} 每槽）",
        f"并行：最多 {PARALLEL} 个文档同时翻译 · 每个文档 {IN_JOB} 路并发段落",
        "高质量模型 Hy-MT3 7B：" + ("已就绪（界面或 ./scripts/yi model set quality 切换）" if q_ok else "未下载（运行 ./scripts/yi model install quality 下载，约 5.2GB）"),
    ]
    if custom_n:
        lines.append(f"自定义 / 热插拔模型：已发现 {custom_n} 个本地 GGUF 模型")
    return "\n".join(lines)


LANG_NAMES = {
    "zh": "简体中文",
    "en": "English",
    "ja": "日本語",
    "ko": "한국어",
    "de": "Deutsch",
    "fr": "Français",
}

_server_proc: subprocess.Popen | None = None
_server_lock = asyncio.Lock()
_lock_fd: int | None = None
_gpu_active = False
_gpu_name = ""
_gpu_probe: dict | None = None
_client: httpx.AsyncClient | None = None

DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=180.0, write=30.0, pool=5.0)


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT,
            trust_env=False,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=24),
        )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        try:
            await _client.aclose()
        except Exception:
            pass
    _client = None


# --------------------------------------------------------------------------- cache

PROMPT_VERSION = "v2"


_cache_store_instance = None


def cache_store() -> CacheStore:
    global _cache_store_instance
    if _cache_store_instance is None:
        _cache_store_instance = CacheStore(CACHE_PATH)
    return _cache_store_instance


def init_cache() -> None:
    cache_store().call(lambda con: None)


def close_cache() -> None:
    global _cache_store_instance
    if _cache_store_instance is not None:
        _cache_store_instance.close()
        _cache_store_instance = None


def glossary_hash(terms: list[dict]) -> str:
    blob = json.dumps(terms, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:12]


def cache_key(src: str, target: str, gl_hash: str, model_id: str | None = None) -> str:
    raw = f"{model_id or MODEL_ID}|{target}|{gl_hash}|{PROMPT_VERSION}|{src}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def cache_get(key: str) -> str | None:
    return cache_store().get(key)


def cache_put(key: str, src: str, dst: str, model_id: str | None = None) -> None:
    cache_store().put(key, src, dst, model_id or MODEL_ID)


def _cache_delete_where(where: str, args=()) -> int:
    def execute(con):
        with con:
            return con.execute("DELETE FROM translations " + where, args).rowcount
    return cache_store().call(execute)


def cache_delete(key: str) -> None:
    _cache_delete_where("WHERE key=?", (key,))


def cache_stats() -> dict:
    def query(con):
        row = con.execute("SELECT COUNT(*), MIN(created_at), MAX(created_at) FROM translations").fetchone()
        models = [r[0] for r in con.execute("SELECT DISTINCT model FROM translations ORDER BY model")]
        return row, models
    row, models = cache_store().call(query)
    size = sum(p.stat().st_size for p in (CACHE_PATH, Path(str(CACHE_PATH) + '-wal')) if p.exists())
    return dict(entries=int(row[0] or 0), models=models, db_bytes=size,
                db_mb=round(size / 1048576, 2), oldest=row[1], newest=row[2],
                prompt_version=PROMPT_VERSION, active_model=MODEL_ID)


def cache_prune(older_than_days: float) -> int:
    return _cache_delete_where("WHERE created_at < ?", (time.time() - max(0.0, float(older_than_days)) * 86400,))


def cache_clear() -> int:
    return _cache_delete_where("")


CACHE_PATH = DATA / "cache.sqlite3"


# ------------------------------------------------------------------------ glossary


_glossary_cache = None
_glossary_signature = None


def get_glossary() -> list[dict]:
    global _glossary_cache, _glossary_signature
    if not GLOSSARY_PATH.exists():
        return []
    signature = (GLOSSARY_PATH.stat().st_mtime_ns, GLOSSARY_PATH.stat().st_size)
    if _glossary_signature == signature and _glossary_cache is not None:
        return [dict(term) for term in _glossary_cache]
    try:
        data = json.loads(GLOSSARY_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []
    terms = data.get("terms", []) if isinstance(data, dict) else []
    out = []
    for t in terms:
        s = str(t.get("source", "")).strip()
        d = str(t.get("target", "")).strip()
        if s and d:
            out.append({"source": s, "target": d})
    _glossary_signature, _glossary_cache = signature, out
    return [dict(term) for term in out]


def save_glossary(terms: list[dict]) -> list[dict]:
    clean = []
    seen = set()
    for t in terms:
        s = str(t.get("source", "")).strip()
        d = str(t.get("target", "")).strip()
        if not s or not d or s in seen:
            continue
        seen.add(s)
        clean.append({"source": s, "target": d})
    tmp = GLOSSARY_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps({"terms": clean}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(GLOSSARY_PATH)
    return clean


GLOSSARY_PATH = DATA / "glossary.json"


# ---------------------------------------------------------------------- server mgmt

_LLAMA_PORT = LLAMA_URL.rsplit(":", 1)[-1]
_PORT_SUFFIX = "" if _LLAMA_PORT == "8081" else f"-{_LLAMA_PORT}"
LLAMA_LOG = DATA / f"llama-server{_PORT_SUFFIX}.log"
SERVER_STATE = DATA / f"llama-server{_PORT_SUFFIX}.json"
LOCK_PATH = DATA / f"llama-server{_PORT_SUFFIX}.lock"


async def server_healthy(timeout: float = 1.5) -> bool:
    """True only when our llama-server is up (/health AND /v1/models)."""
    try:
        client = _get_client()
        r = await client.get(f"{LLAMA_URL}/health", timeout=timeout)
        if r.status_code != 200:
            return False
        m = await client.get(f"{LLAMA_URL}/v1/models", timeout=timeout)
        return m.status_code == 200
    except Exception:
        return False


# ----------------------------------------------------------------- device probing


def _device_pref() -> str:
    pref = os.environ.get("DOC_TRANSLATOR_DEVICE") or _cfg("device") or "auto"
    pref = str(pref).strip().lower()
    return pref if pref in ("auto", "gpu", "cpu") else "auto"


def probe_gpu(force: bool = False) -> tuple[bool, str]:
    """Return (usable, name). Uses nvidia-smi when available, else checks device nodes."""
    global _gpu_probe
    if _gpu_probe is not None and not force:
        return bool(_gpu_probe["usable"]), str(_gpu_probe["name"])
    usable, name = False, ""
    try:
        out = subprocess.run(
            [nvidia_smi_command(), "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0,
        )
        if out.returncode == 0 and out.stdout.strip():
            usable = True
            name = out.stdout.strip().splitlines()[0].strip()
    except Exception:
        pass
    if not usable and Path("/dev/nvidia0").exists() and Path("/dev/nvidiactl").exists():
        usable, name = True, "NVIDIA GPU (CUDA)"
    _gpu_probe = {"usable": usable, "name": name}
    return usable, name


def desired_mode() -> str:
    """auto: GPU when usable, otherwise CPU. Override: DOC_TRANSLATOR_DEVICE / config device."""
    pref = _device_pref()
    if Path(LLAMA_BIN).parent.name == "llama-cpu":
        return "cpu"
    if pref == "cpu":
        return "cpu"
    if pref == "gpu":
        return "gpu"
    usable, _ = probe_gpu()
    return "gpu" if usable else "cpu"


def device_banner() -> str:
    mode = desired_mode()
    usable, name = probe_gpu()
    if mode == "gpu":
        if usable:
            return f"计算设备：{name or 'NVIDIA GPU'}（CUDA 加速）"
        return "计算设备：CPU 回退（已指定 GPU，但未检测到可用 CUDA 设备）"
    if usable:
        return f"计算设备：CPU（DOC_TRANSLATOR_DEVICE=cpu；已检测到 {name}）"
    return "计算设备：CPU（未检测到可用 CUDA 设备，或 nvidia-smi 不可用）"


def _read_state() -> dict:
    try:
        data = json.loads(SERVER_STATE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_state(state: dict) -> None:
    try:
        SERVER_STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _port() -> str:
    return LLAMA_URL.rsplit(":", 1)[-1]


def _llama_pids_for_port(port: str) -> list[int]:
    # Only adopt a process whose saved creation time and executable match our state.
    # Never scan and terminate an unrelated service just because it uses a port.
    import psutil
    state = _read_state()
    pid = state.get("pid")
    if not isinstance(pid, int) or not state.get("process_created") or str(state.get("port")) != str(port):
        return []
    try:
        process = psutil.Process(pid)
        if abs(process.create_time() - state["process_created"]) > 0.01:
            return []
        if Path(process.exe()).resolve() != Path(state.get("executable", LLAMA_BIN)).resolve():
            return []
        args = process.cmdline()
        if "--port" not in args or args[args.index("--port") + 1] != str(port):
            return []
        return [pid]
    except (psutil.Error, OSError, IndexError):
        return []


def _stop_our_llama(port: str) -> None:
    import psutil
    processes = []
    for pid in _llama_pids_for_port(port):
        try:
            process = psutil.Process(pid)
            process.terminate()
            processes.append(process)
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(processes, timeout=4)
    for process in alive:
        try:
            process.kill()
        except psutil.Error:
            pass


def _rotate_log(path: Path, limit: int = 8 * 1024 * 1024) -> None:
    try:
        if path.exists() and path.stat().st_size > limit:
            prev = path.with_name(path.name + ".1")
            try:
                prev.unlink()
            except Exception:
                pass
            path.replace(prev)
    except Exception:
        pass


def _gpu_from_log(offset: int) -> bool | None:
    """Inspect llama-server output appended since `offset` to confirm real offload."""
    try:
        with open(LLAMA_LOG, "rb") as f:
            f.seek(offset)
            chunk = f.read().decode("utf-8", "ignore")
    except Exception:
        return None
    m = re.search(r"offloaded\s+(\d+)/(\d+)\s+layers to GPU", chunk)
    if m:
        return int(m.group(1)) > 0
    if "no usable GPU found" in chunk or "failed to initialize CUDA" in chunk:
        return False
    return None


_lifecycle_lock = None


def _try_lock() -> int | None:
    global _lifecycle_lock
    lock = FileLock(LOCK_PATH)
    if not lock.acquire():
        return None
    _lifecycle_lock = lock
    return lock.fd


def _release_lock() -> None:
    global _lock_fd, _lifecycle_lock
    if _lifecycle_lock is not None:
        _lifecycle_lock.release()
        _lifecycle_lock = None
    _lock_fd = None


async def _port_open(port: str) -> bool:
    def probe() -> bool:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.4)
                return s.connect_ex(("127.0.0.1", int(port))) == 0
        except Exception:
            return False

    return await asyncio.to_thread(probe)


async def _models_ok(timeout: float = 1.5) -> tuple[bool, list[str]]:
    try:
        client = _get_client()
        r = await client.get(f"{LLAMA_URL}/v1/models", timeout=timeout)
        if r.status_code != 200:
            return False, []
        body = r.json()
        items = body.get("data") if isinstance(body, dict) else None
        ids = [str(i.get("id", "")) for i in items or [] if isinstance(i, dict)]
        return True, ids
    except Exception:
        return False, []


def _is_our_model(ids: list[str]) -> bool:
    want = Path(MODEL_PATH).name
    return any(i == MODEL_PATH or Path(i).name == want for i in ids)


async def _probe_port(port: str) -> str:
    """Classify what listens on the llama port: 'ours' | 'foreign' | 'down'."""
    if await server_healthy(1.2):
        ok, ids = await _models_ok(1.2)
        if ok and _is_our_model(ids):
            return "ours"
        return "foreign"
    if await _port_open(port):
        return "foreign"
    return "down"


async def _wait_port_free(port: str, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not await _port_open(port):
            return True
        await asyncio.sleep(0.2)
    return not await _port_open(port)


def _managed_state_ok(mode: str) -> bool:
    st = _read_state()
    if not st:
        return True  # unmanaged healthy server serving our model: adopt as-is
    return (
        st.get("model") == MODEL_ID
        and st.get("mode") == mode
        and int(st.get("parallel") or LLAMA_PARALLEL) == LLAMA_PARALLEL
        and int(st.get("ctx") or LLAMA_CTX) == LLAMA_CTX
    )


def _adopt_existing(name: str) -> None:
    """Adopt a healthy llama-server we didn't spawn; trust state file if its pid is alive."""
    global _gpu_active, _gpu_name, _slot_ctx
    st = _read_state()
    pid = st.get("pid")
    alive = False
    if isinstance(pid, int) and pid > 0:
        try:
            alive = pid in _llama_pids_for_port(_port())
        except Exception:
            alive = False
    _gpu_active = bool(st.get("gpu_active", False)) if alive else False
    _gpu_name = str(st.get("gpu_name") or (name if _gpu_active else "") or "")
    if alive:
        try:
            _slot_ctx = int(st.get("slot_ctx") or 0) or max(512, LLAMA_CTX // max(1, LLAMA_PARALLEL))
        except Exception:
            _slot_ctx = max(512, LLAMA_CTX // max(1, LLAMA_PARALLEL))
    else:
        _slot_ctx = max(512, LLAMA_CTX // max(1, LLAMA_PARALLEL))


def _port_busy_error(port: str) -> str:
    return (
        f"端口 {port} 已被其他程序占用（不是 {MODEL_ID} 翻译服务）。"
        f"请停止占用该端口的进程，或设置 LLAMA_URL 指向其他端口。"
    )


async def _fetch_props() -> dict:
    """Read llama-server /props to learn the real per-slot context size."""
    try:
        client = _get_client()
        r = await client.get(f"{LLAMA_URL}/props", timeout=3.0)
        if r.status_code == 200:
            d = r.json()
            dgs = d.get("default_generation_settings") or {}
            n = dgs.get("n_ctx") or d.get("n_ctx")
            if isinstance(n, int) and n > 0:
                return {"slot_ctx": n, "total_slots": d.get("total_slots") or LLAMA_PARALLEL}
    except Exception:
        pass
    return {}


async def ensure_server(timeout: float = 120.0) -> None:
    """Ensure exactly one llama-server for the active model is serving; safe across processes."""
    async with _server_lock:
        await _ensure_server_locked(timeout)


async def _ensure_server_locked(timeout: float = 120.0) -> None:
    global _server_proc, _gpu_active, _gpu_name, _lock_fd, _slot_ctx, LLAMA_BIN
    mode = desired_mode()
    port = _port()
    usable, name = probe_gpu()
    deadline = time.time() + timeout

    # ---- Phase 1: adopt an already healthy server, or take the lifecycle lock.
    while True:
        status = await _probe_port(port)
        owns_lock = _lock_fd is not None
        if status == "ours":
            if owns_lock and not _managed_state_ok(mode):
                _stop_our_llama(port)
                if not await _wait_port_free(port, 5.0):
                    raise RuntimeError(f"端口 {port} 被占用，无法重启翻译服务")
                status = "down"
            else:
                _adopt_existing(name)
                return
        if status == "foreign":
            pids = _llama_pids_for_port(port)
            if pids and owns_lock:
                _stop_our_llama(port)
                if not await _wait_port_free(port, 5.0):
                    raise RuntimeError(f"端口 {port} 被占用，无法重启翻译服务")
                status = "down"
            elif pids:
                # A stale/unmanaged llama-server on our port: try to take over.
                fd = _try_lock()
                if fd is not None:
                    _lock_fd = fd
                    _stop_our_llama(port)
                    if not await _wait_port_free(port, 5.0):
                        _release_lock()
                        raise RuntimeError(f"端口 {port} 被占用，无法重启翻译服务")
                    status = "down"
                elif time.time() < deadline:
                    await asyncio.sleep(0.5)
                    continue
                else:
                    raise RuntimeError("等待另一个译阅实例释放翻译服务超时")
            elif await _port_open(port):
                raise RuntimeError(_port_busy_error(port))
            else:
                status = "down"
        if status == "down":
            if _lock_fd is None:
                _lock_fd = _try_lock()
            if _lock_fd is not None:
                break
            # Another instance owns the lifecycle; wait for its server to come up.
            if time.time() >= deadline:
                raise RuntimeError("等待另一个译阅实例启动翻译服务超时")
            await asyncio.sleep(0.5)
            continue

    # ---- Phase 2: we hold the lock. Prepare runtime if missing, validate model, start server.
    if not Path(LLAMA_BIN).exists():
        try:
            LLAMA_BIN = await asyncio.to_thread(engine_manager.ensure_engine)
        except Exception as error:
            _release_lock()
            raise RuntimeError(f"找不到 llama-server 且自动准备推理引擎失败：{error}")
        deadline = time.time() + timeout
    if not Path(MODEL_PATH).exists():
        _release_lock()
        raise RuntimeError(f"找不到翻译模型：{MODEL_PATH}")

    ngl = "99" if mode == "gpu" else "0"
    cmd = [
        LLAMA_BIN,
        "-m", MODEL_PATH,
        "-ngl", ngl,
        "-t", str(LLAMA_THREADS),
        "-c", str(LLAMA_CTX),
        "-np", str(LLAMA_PARALLEL),
        "-lv", str(_env_int("LLAMA_LOG_VERBOSITY", 4)),
        "--host", "127.0.0.1",
        "--port", port,
    ]

    def _cleanup_proc() -> None:
        global _server_proc
        proc = _server_proc
        _server_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    last_err = ""
    for attempt in range(1, 4):
        # Re-check the port: another process may have won the race between turns.
        status = await _probe_port(port)
        if status == "ours":
            _adopt_existing(name)
            return
        if status == "foreign":
            pids = _llama_pids_for_port(port)
            if pids:
                _stop_our_llama(port)
                await _wait_port_free(port, 5.0)
            elif await _port_open(port):
                _release_lock()
                raise RuntimeError(_port_busy_error(port))

        _rotate_log(LLAMA_LOG)
        try:
            log_start = LLAMA_LOG.stat().st_size
        except Exception:
            log_start = 0
        log = open(LLAMA_LOG, "ab")
        try:
            _server_proc = external_popen(
                cmd, stdout=log, stderr=subprocess.STDOUT, cwd=str(Path(cmd[0]).resolve().parent),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            )
        finally:
            log.close()

        ready = False
        try:
            while time.time() < deadline:
                if await server_healthy(1.0):
                    ready = True
                    break
                if _server_proc.poll() is not None:
                    last_err = f"进程提前退出（code {_server_proc.returncode}）"
                    break
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            _cleanup_proc()
            _release_lock()
            raise

        if ready and _server_proc is not None:
            detected = _gpu_from_log(log_start)
            _gpu_active = bool(detected)  # Report confirmed offload, not just a detected NVIDIA device.
            _gpu_name = name or ("NVIDIA GPU (CUDA)" if _gpu_active else "")
            props = await _fetch_props()
            try:
                _slot_ctx = int(props.get("slot_ctx") or 0) or max(512, LLAMA_CTX // max(1, LLAMA_PARALLEL))
            except Exception:
                _slot_ctx = max(512, LLAMA_CTX // max(1, LLAMA_PARALLEL))
            _write_state(
                {
                    "pid": _server_proc.pid,
                    "process_created": __import__("psutil").Process(_server_proc.pid).create_time(),
                    "executable": str(Path(cmd[0]).resolve()),
                    "mode": mode,
                    "gpu_active": _gpu_active,
                    "gpu_name": _gpu_name,
                    "model": MODEL_ID,
                    "model_mode": ACTIVE_MODE,
                    "port": port,
                    "parallel": LLAMA_PARALLEL,
                    "in_job": IN_JOB,
                    "ctx": LLAMA_CTX,
                    "slot_ctx": _slot_ctx,
                    "started_at": time.time(),
                }
            )
            return

        _cleanup_proc()
        if mode == "gpu" and _device_pref() == "auto":
            # The packaged CUDA DLLs/driver may be unusable even when nvidia-smi
            # succeeds. Use the separately bundled CPU executable on retry.
            cpu = Path(LLAMA_BIN).parent.parent / "llama-cpu" / Path(LLAMA_BIN).name
            if cpu.is_file():
                cmd[0] = str(cpu)
                cmd[cmd.index("-ngl") + 1] = "0"
                mode = "cpu"
                print("[device] GPU 引擎启动失败，改用 CPU", flush=True)
        if time.time() >= deadline:
            _release_lock()
            raise RuntimeError("等待本地翻译服务超时")
        await asyncio.sleep(0.8 * attempt)

    _release_lock()
    raise RuntimeError(
        f"llama-server 启动失败（端口 {port}，{last_err or '详见 data/llama-server.log'}）"
    )


def _stop_server_impl() -> None:
    global _server_proc, _gpu_active
    owns = _lock_fd is not None
    if _server_proc is not None and _server_proc.poll() is None:
        _server_proc.terminate()
        try:
            _server_proc.wait(timeout=5)
        except Exception:
            _server_proc.kill()
    _server_proc = None
    if owns:
        try:
            _stop_our_llama(_port())
        except Exception:
            pass
        try:
            SERVER_STATE.unlink()
        except Exception:
            pass
        _release_lock()
    _gpu_active = False


def stop_server() -> None:
    _stop_server_impl()


async def switch_mode(mode: str, timeout: float = 180.0) -> None:
    """Switch the active translation model tier (restarts llama-server with the new weights)."""
    specs = _all_model_specs()
    if mode not in specs:
        raise ValueError(f"未知模型档位：{mode}")
    if not Path(specs[mode]["path"]).exists():
        raise RuntimeError(f"模型文件不存在：{specs[mode]['path']}")
    async with _server_lock:
        if mode != ACTIVE_MODE:
            _stop_server_impl()
            set_active_mode(mode, persist=True)
        await _ensure_server_locked(timeout)


def slot_ctx() -> int:
    return _slot_ctx or max(512, LLAMA_CTX // max(1, LLAMA_PARALLEL))


def server_status() -> dict:
    usable, name = probe_gpu()
    spec = _all_model_specs().get(ACTIVE_MODE) or _BUILTIN_SPECS["fast"]
    return {
        "url": LLAMA_URL,
        "model": MODEL_ID,
        "model_mode": ACTIVE_MODE,
        "mode_label": spec["label"],
        "mode_short": spec["short"],
        "running": _server_proc is not None and _server_proc.poll() is None,
        "gpu": bool(_gpu_active),
        "gpu_available": bool(usable),
        "gpu_name": _gpu_name or name,
        "preferred": desired_mode(),
        "threads": LLAMA_THREADS,
        "parallel": LLAMA_PARALLEL,
        "in_job": IN_JOB,
        "ctx": LLAMA_CTX,
        "slot_ctx": slot_ctx(),
    }


# ----------------------------------------------------------------------- translation


class LLMError(RuntimeError):
    """Permanent translation failure."""


class LLMTransientError(LLMError):
    """Retryable: network hiccup, timeout, 429/5xx."""


class LLMTruncatedError(LLMError):
    def __init__(self, partial: str = ""):
        super().__init__("模型输出被截断（达到最大 token 数）")
        self.partial = partial


def _system_prompt(target: str, terms: list[dict], context: str | None = None) -> str:
    name = LANG_NAMES.get(target, target)
    prompt = (
        f"你是专业的学术文献翻译。请把用户给出的文本翻译成{name}。要求：准确、完整、通顺、保持学术语气；"
        "只输出译文，不要解释，也不要添加“译文：”之类的前缀；"
        "公式、变量符号、数字、引用标记（如 [12]）、网址和专业名词缩写保持原样。"
    )
    if terms:
        pairs = "；".join(f"{t['source']} → {t['target']}" for t in terms[:60])
        prompt += f"\n必须遵守以下术语对应：{pairs}。"
    if context:
        prompt += (
            "\n上文已译内容（仅用于保持衔接与术语一致，不要翻译、不要复述）：" + context
        )
    return prompt


def _output_budget(text: str, system: str) -> int:
    base = min(1600, max(256, int(len(text) * 2.0) + 96))
    budget = slot_ctx() - int(len(system) * 0.8) - int(len(text) * 0.55) - 64
    if budget < 128:
        raise LLMTruncatedError("")
    return min(base, budget)


class _ThinkFilter:
    """Strip leading <think>...</think> or <thought>...</thought> blocks across streaming chunks."""

    _OPEN_TAGS = (("<think>", "</think>"), ("<thought>", "</thought>"))

    def __init__(self, enabled: bool = True) -> None:
        self._state = "detect" if enabled else "pass"
        self._buf = ""
        self._close = ""

    def feed(self, chunk: str) -> str:
        if not chunk and not self._buf:
            return ""
        if self._state == "pass":
            return chunk
        self._buf += chunk
        if self._state == "detect":
            stripped = self._buf.lstrip()
            if not stripped:
                return ""
            low = stripped.lower()
            for open_tag, close_tag in self._OPEN_TAGS:
                if low.startswith(open_tag):
                    self._close = close_tag
                    self._buf = stripped[len(open_tag):]
                    self._state = "skip"
                    return self.feed("")
            if any(open_tag.startswith(low) for open_tag, _ in self._OPEN_TAGS):
                return ""
            out = self._buf
            self._buf = ""
            self._state = "pass"
            return out
        if self._state == "skip":
            idx = self._buf.lower().find(self._close)
            if idx == -1:
                keep = len(self._close)
                if len(self._buf) > keep:
                    self._buf = self._buf[-keep:]
                return ""
            rest = self._buf[idx + len(self._close):]
            self._buf = rest
            self._state = "trim"
            return self.feed("")
        if self._state == "trim":
            out = self._buf.lstrip()
            if not out:
                return ""
            self._buf = ""
            self._state = "pass"
            return out
        return ""

    def flush(self) -> str:
        if self._state == "detect":
            out = self._buf
            self._buf = ""
            self._state = "pass"
            return out
        self._buf = ""
        self._state = "pass"
        return ""


async def translate_stream(
    text: str,
    target: str,
    terms: list[dict],
    on_delta,
    *,
    context: str | None = None,
    max_tokens: int | None = None,
) -> str:
    """Stream one chunk through llama-server's OpenAI-compatible chat endpoint."""
    system = _system_prompt(target, terms, context)
    strip_think = bool((_all_model_specs().get(ACTIVE_MODE) or {}).get("strip_think", True))
    think_filter = _ThinkFilter(enabled=strip_think)
    payload = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": text},
        ],
        "temperature": 0.1,
        "top_p": 0.9,
        "max_tokens": min(int(max_tokens), _output_budget(text, system)) if max_tokens is not None else _output_budget(text, system),
        "stream": True,
        "cache_prompt": True,
    }
    full = ""
    finish: str | None = None
    client = _get_client()
    try:
        async with client.stream(
            "POST", f"{LLAMA_URL}/v1/chat/completions", json=payload, timeout=DEFAULT_TIMEOUT
        ) as resp:
            if resp.status_code != 200:
                body = (await resp.aread()).decode("utf-8", "ignore")[:300]
                msg = f"翻译服务返回 {resp.status_code}: {body}"
                if resp.status_code in (408, 425, 429) or resp.status_code >= 500:
                    raise LLMTransientError(msg)
                raise LLMError(msg)
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except Exception:
                    continue
                choices = obj.get("choices") or []
                if not choices:
                    continue
                ch = choices[0]
                fr = ch.get("finish_reason")
                if fr:
                    finish = str(fr)
                delta = (ch.get("delta") or {}).get("content") or ""
                if delta:
                    cleaned = think_filter.feed(delta)
                    if cleaned:
                        full += cleaned
                        await on_delta(cleaned)
    except LLMError:
        raise
    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, httpx.StreamError) as e:
        raise LLMTransientError(f"连接翻译服务失败：{type(e).__name__}: {e}") from e
    tail = think_filter.flush()
    if tail:
        full += tail
        await on_delta(tail)
    if finish == "length":
        raise LLMTruncatedError(full)
    if finish is None:
        raise LLMTransientError("连接翻译服务提前结束（未收到结束标记）")
    return full.strip()

