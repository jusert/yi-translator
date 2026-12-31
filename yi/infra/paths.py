"""Read-only application assets and separately writable user/model directories."""
from __future__ import annotations
import json
import os
import sys
from pathlib import Path

FROZEN = bool(getattr(sys, 'frozen', False))
APP_ROOT = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parents[2]
RESOURCE_ROOT = Path(getattr(sys, '_MEIPASS', APP_ROOT))


def user_root():
    explicit = os.environ.get('DOC_TRANSLATOR_DATA_DIR')
    if explicit:
        return Path(explicit).expanduser().resolve()
    if os.environ.get('YI_PORTABLE') == '1' or (APP_ROOT / 'portable.flag').exists():
        return APP_ROOT / 'user-data'
    if not FROZEN:
        return APP_ROOT / 'data'
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA', Path.home() / 'AppData/Local')) / 'Yi'
    return Path(os.environ.get('XDG_DATA_HOME', Path.home() / '.local/share')) / 'yi'


DATA = user_root()


def _merge(base, override):
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config():
    result = {}
    candidates = [RESOURCE_ROOT / 'presets/defaults.json']
    if not FROZEN:
        candidates.append(APP_ROOT / 'config.json')
    candidates.append(DATA / 'config.json')
    for path in candidates:
        if path.exists():
            value = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(value, dict):
                raise ValueError(f'配置文件必须是对象: {path}')
            _merge(result, value)
    return result


def model_root():
    configured = os.environ.get('YI_MODEL_DIR') or load_config().get('model_dir')
    if not configured:
        return DATA / 'models'
    p = Path(configured).expanduser()
    return p.resolve() if p.is_absolute() else (APP_ROOT / p).resolve()


def engine_binary():
    explicit = os.environ.get('LLAMA_BIN')
    if explicit:
        return explicit
    exe = 'llama-server.exe' if os.name == 'nt' else 'llama-server'
    cfg = load_config()
    engine = cfg.get('engine', 'llama-cpu')
    if engine == 'auto':
        import subprocess
        nvidia = False
        try:
            from yi.infra.platform_support import nvidia_smi_command
            nvidia = subprocess.run([nvidia_smi_command(),'-L'],capture_output=True,timeout=3,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0).returncode == 0
        except (OSError,subprocess.TimeoutExpired):
            pass
        engine = 'llama-cuda' if nvidia and cfg.get('device','auto') != 'cpu' else 'llama-cpu'
        if engine == 'llama-cuda' and not any((root/'runtimes'/engine/exe).exists() for root in (DATA,APP_ROOT,RESOURCE_ROOT)):
            engine = 'llama-cpu' 
    for root in (DATA, APP_ROOT, RESOURCE_ROOT):
        p = root / 'runtimes' / engine / exe
        if p.is_file():
            return str(p)
    legacy = Path('/opt/llama.cpp/build/bin/llama-server')
    return str(legacy) if os.name != 'nt' and legacy.exists() else str(APP_ROOT / 'runtimes' / engine / exe)

