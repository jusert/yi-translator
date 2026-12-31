"""Spawned PDF workers; document handles never leave their owning process."""
from __future__ import annotations
import asyncio
import multiprocessing
import hashlib
import json
import shutil
import time
from pathlib import Path
from functools import lru_cache
from concurrent.futures import ProcessPoolExecutor


def _page_count(path):
    import pymupdf
    with pymupdf.open(path) as doc:
        return doc.page_count


@lru_cache(maxsize=128)
def _fingerprint(path, mtime_ns, size):
    from importlib.metadata import version
    digest = hashlib.sha256()
    digest.update(('yi-parser-v3|' + version('pymupdf') + '|' + version('rapidocr')).encode())
    with open(path, 'rb') as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_page(path, index, out_dir, cache_dir=None):
    import pymupdf
    from yi.domain import docparse
    if cache_dir is None:
        with pymupdf.open(path) as doc:
            return docparse.parse_page(doc, index, out_dir)
    from yi.infra.platform_support import FileLock
    stat = Path(path).stat()
    folder = Path(cache_dir) / _fingerprint(path, stat.st_mtime_ns, stat.st_size)
    folder.mkdir(parents=True, exist_ok=True)
    record = folder / f'page-{index + 1:03d}.json'
    image = folder / f'page-{index + 1:03d}.png'
    lock = FileLock(folder / f'page-{index + 1:03d}.lock')
    deadline = time.monotonic() + 60
    while not lock.acquire():
        if time.monotonic() >= deadline:
            raise TimeoutError('等待解析缓存超时')
        time.sleep(.05)
    try:
        cached = None
        if record.exists() and image.exists():
            try:
                cached = json.loads(record.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                pass
        if cached is None:
            with pymupdf.open(path) as doc:
                meta, blocks = docparse.parse_page(doc, index, folder)
            cached = {'meta': meta, 'blocks': blocks}
            tmp = record.with_suffix('.json.tmp')
            tmp.write_text(json.dumps(cached, ensure_ascii=False), encoding='utf-8')
            tmp.replace(record)
        target = Path(out_dir) / image.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(image, target)
        return cached['meta'], cached['blocks']
    finally:
        lock.release()


class ParseRuntime:
    def __init__(self, workers=1, cache_dir=None):
        self.cache_dir = str(cache_dir) if cache_dir is not None else None
        self._pool = ProcessPoolExecutor(max_workers=max(1, int(workers)),
                                         mp_context=multiprocessing.get_context('spawn'))

    async def call(self, fn, *args):
        future = asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # A cancelled await does not stop native work. Drain it before deleting
            # job files or declaring the request's resources released.
            while not future.done():
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            raise

    async def page_count(self, path):
        return await self.call(_page_count, str(path))

    async def parse_page(self, path, index, out_dir):
        return await self.call(_parse_page, str(path), index, str(out_dir), self.cache_dir)

    async def close(self):
        await asyncio.to_thread(self._pool.shutdown, wait=True, cancel_futures=True)

