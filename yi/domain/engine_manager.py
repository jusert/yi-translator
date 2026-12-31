"""Locked llama-server runtime: reuse an installed copy, otherwise fetch and extract into DATA/runtimes."""
from __future__ import annotations
import json
import os
from pathlib import Path
import shutil
import tarfile
import zipfile

from yi.infra.downloads import download
from yi.infra.paths import DATA, RESOURCE_ROOT, engine_binary, load_config
from yi.infra.platform_support import FileLock

EXE = 'llama-server.exe' if os.name == 'nt' else 'llama-server'


def _lock() -> dict:
    return json.loads((RESOURCE_ROOT / 'packaging/engines.lock.json').read_text(encoding='utf-8'))


def engine_name() -> str:
    """Runtime directory name to prepare when nothing is installed yet."""
    if os.name != 'nt':
        return 'llama-cpu'
    return 'llama-cuda' if load_config().get('engine', 'auto') == 'llama-cuda' else 'llama-cpu'


def _items(name: str, manifest: dict) -> list[dict]:
    if os.name == 'nt':
        items = manifest.get('engines', {}).get(name)
        if not items:
            raise RuntimeError(f'引擎清单中没有 {name}（仅支持 llama-cpu / llama-cuda）')
        return items
    if name != 'llama-cpu' or not manifest.get('linux_cpu'):
        raise RuntimeError('当前平台仅支持自动准备 llama-cpu 引擎')
    return [manifest['linux_cpu']]


def _urls(item: dict) -> list[tuple[str, str]]:
    # Optional comma-separated URL prefixes for domestic mirrors, e.g. YI_ENGINE_MIRRORS=https://gh-proxy.example/
    prefixes = [p.strip() for p in os.environ.get('YI_ENGINE_MIRRORS', '').split(',') if p.strip()]
    return [(f'mirror {prefix}', prefix.rstrip('/') + '/' + item['url']) for prefix in prefixes] + [('github', item['url'])]


def _extract(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    lower = archive.name.lower()
    if lower.endswith('.zip'):
        with zipfile.ZipFile(archive) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                filename = Path(member.filename.replace('\\', '/')).name
                if not filename:
                    continue
                if (Path(filename).suffix.lower() in ('.exe', '.dll', '.txt', '.json')
                        or filename.lower().startswith(('license', 'copying', 'notice'))):
                    with zf.open(member) as src, (dest / filename).open('wb') as out:
                        shutil.copyfileobj(src, out)
    elif lower.endswith(('.tar.gz', '.tgz')):
        with tarfile.open(archive) as tar:
            files = {Path(m.name).name: m for m in tar.getmembers() if m.isfile()}
            for filename, member in files.items():
                if filename == EXE or '.so' in filename:
                    with tar.extractfile(member) as src, (dest / filename).open('wb') as out:
                        shutil.copyfileobj(src, out)
                    if filename == EXE:
                        (dest / filename).chmod(0o755)
            for member in tar.getmembers():
                if member.issym() and '.so' in member.name:
                    filename = Path(member.name).name
                    target = Path(member.linkname).name
                    if (dest / target).is_file() and not (dest / filename).exists():
                        (dest / filename).symlink_to(target)
    else:
        raise RuntimeError('不支持的引擎压缩格式：' + archive.name)


def ensure_engine(progress=None, cancel_event=None) -> str:
    """Return the configured llama-server path, downloading and extracting the locked runtime if absent."""
    existing = Path(engine_binary())
    if existing.is_file():
        return str(existing)
    explicit = os.environ.get('LLAMA_BIN')
    if explicit:
        raise RuntimeError(f'LLAMA_BIN 指定的 llama-server 不存在：{explicit}')
    name = engine_name()
    items = _items(name, _lock())
    target = DATA / 'runtimes' / name
    with FileLock(DATA / 'runtimes/.install.lock'):
        found = target / EXE
        if found.is_file():
            return str(found)
        cache = DATA / 'downloads'
        cache.mkdir(parents=True, exist_ok=True)
        total = sum(int(item.get('bytes') or 0) for item in items)
        print(f'[engine] 未找到 llama-server，正在下载 {name} 推理引擎（约 {total / 1048576:.0f} MB）…', flush=True)
        for item in items:
            archive = cache / item['filename']
            download(_urls(item), archive, item['bytes'], item['sha256'],
                     progress=progress, cancel_event=cancel_event, label='引擎')
            _extract(archive, target)
        if not found.is_file():
            raise RuntimeError(f'引擎解压后仍缺少 {EXE}：{found}')
        if os.name != 'nt':
            found.chmod(0o755)
        print(f'[engine] 推理引擎已就绪：{found}', flush=True)
        return str(found)

