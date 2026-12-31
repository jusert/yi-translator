import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from yi.infra.storage import CacheStore, SnapshotWriter
from yi.infra.platform_support import FileLock

class StorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_cache_roundtrip_and_reopen(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'cache.sqlite3';store=CacheStore(path)
            await asyncio.gather(*(store.aput(str(i),'src',str(i),'m') for i in range(40)))
            self.assertEqual(await store.aget('20'),'20')
            store.close();store=CacheStore(path)
            self.assertEqual(store.get('20'),'20');store.close()

    async def test_snapshot_order(self):
        with tempfile.TemporaryDirectory() as d:
            w=SnapshotWriter();path=Path(d)/'job.json'
            for i in range(20): w.submit(path,{'revision':i})
            await w.flush()
            self.assertEqual(json.loads(path.read_text())['revision'],19)
            w.close()

    async def test_file_lock_excludes_and_releases(self):
        with tempfile.TemporaryDirectory() as d:
            a=FileLock(Path(d)/'lock');b=FileLock(Path(d)/'lock')
            self.assertTrue(a.acquire());self.assertFalse(b.acquire())
            a.release();self.assertTrue(b.acquire());b.release()

