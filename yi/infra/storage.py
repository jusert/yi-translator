"""A SQLite owner thread and ordered atomic snapshot writes.

SQLite connections never cross threads; async callers never block the event loop.
"""
from __future__ import annotations
import asyncio
import json
import logging
import sqlite3
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger(__name__)


class CacheStore:
    def __init__(self, path):
        self.path = Path(path)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='yi-cache')
        self._conn = None

    def _execute(self, fn):
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, timeout=10)
            self._conn.execute('PRAGMA journal_mode=WAL')
            self._conn.execute('CREATE TABLE IF NOT EXISTS translations ('
                               'key TEXT PRIMARY KEY, src TEXT, dst TEXT, model TEXT, created_at REAL)')
            self._conn.commit()
        return fn(self._conn)

    def submit(self, fn):
        return self._pool.submit(self._execute, fn)

    def call(self, fn):
        return self.submit(fn).result()

    async def acall(self, fn):
        return await asyncio.wrap_future(self.submit(fn))

    @staticmethod
    def _get(conn, key):
        row = conn.execute('SELECT dst FROM translations WHERE key=?', (key,)).fetchone()
        return row[0] if row else None

    def get(self, key):
        return self.call(lambda c: self._get(c, key))

    async def aget(self, key):
        return await self.acall(lambda c: self._get(c, key))

    @staticmethod
    def _put(conn, key, src, dst, model):
        with conn:
            conn.execute('INSERT OR REPLACE INTO translations VALUES (?,?,?,?,?)',
                         (key, src, dst, model, time.time()))

    def put(self, key, src, dst, model):
        return self.call(lambda c: self._put(c, key, src, dst, model))

    async def aput(self, key, src, dst, model):
        return await self.acall(lambda c: self._put(c, key, src, dst, model))

    def close(self):
        def close_conn():
            if self._conn is not None:
                self._conn.close()
                self._conn = None
        self._pool.submit(close_conn).result()
        self._pool.shutdown(wait=True)


class SnapshotWriter:
    def __init__(self):
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='yi-snapshot')
        self._pending = {}
        self.errors = {}
        self._latest = {}
        self._running = set()
        self._lock = threading.Lock()

    @staticmethod
    def _write(path, snapshot):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + '.tmp')
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding='utf-8')
        tmp.replace(path)

    def submit(self, path, snapshot):
        path = Path(path)
        with self._lock:
            self._latest[path] = snapshot
            if path not in self._running:
                self._running.add(path)
                self._pending[path] = self._pool.submit(self._drain, path)
            return self._pending[path]

    def _drain(self, path):
        while True:
            with self._lock:
                snapshot = self._latest.pop(path, None)
                if snapshot is None:
                    self._running.remove(path)
                    return
            for attempt in range(3):
                try:
                    self._write(path, snapshot)
                    self.errors.pop(str(path), None)
                    break
                except Exception as error:
                    self.errors[str(path)] = str(error)
                    if attempt == 2:
                        log.exception('任务快照写入失败: %s', path)
                        with self._lock:
                            self._running.discard(path)
                        raise
                    time.sleep(.1 * (2 ** attempt))

    async def flush(self):
        futures = list(self._pending.values())
        if futures:
            await asyncio.gather(*(asyncio.wrap_future(f) for f in futures))
        self._pending.clear()

    async def barrier(self, path):
        f = self._pending.get(Path(path))
        if f:
            await asyncio.wrap_future(f)

    def close(self):
        self._pool.shutdown(wait=True)

