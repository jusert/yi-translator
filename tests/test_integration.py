"""Real PDF process + ASGI API, with a local mock model (no network inference)."""
import asyncio
import importlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import httpx

_DATA = tempfile.TemporaryDirectory(prefix='yi-api-tests-')
os.environ['DOC_TRANSLATOR_DATA_DIR'] = _DATA.name


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_parse_translate_cache_export_and_resume(self):
        from yi.application import app
        calls=[]
        async def ready(): pass
        async def translate(text,target,terms,delta,**kwargs):
            calls.append(text)
            await delta('译文：'+text)
            return '译文：'+text
        async def healthy(*args): return False
        with patch('yi.domain.llm.ensure_server',ready), patch('yi.domain.llm.translate_stream',translate), patch('yi.domain.llm.server_healthy',healthy), patch('yi.domain.llm.stop_server'):
            async with app.lifespan(app.app):
                transport=httpx.ASGITransport(app=app.app)
                async with httpx.AsyncClient(transport=transport,base_url='http://test') as client:
                    pdf=Path('samples/sample-paper.pdf').read_bytes()
                    response=await client.post('/api/jobs',files={'file':('中文 paper.pdf',pdf,'application/pdf')})
                    self.assertEqual(response.status_code,200,response.text)
                    jid=response.json()['id'];job=app.manager.jobs[jid]
                    await asyncio.wait_for(job.task,30)
                    self.assertEqual(job.status,'parsed')
                    self.assertGreater(len(job.blocks),0)
                    # Exercise real scheduler and pipeline without touching model switching.
                    job.status='queued'
                    await asyncio.wait_for(app.manager._run(job),10)
                    self.assertEqual(job.status,'done')
                    self.assertEqual(job.stats['failed'],0)
                    initial=len(calls)
                    self.assertGreater(initial,0)
                    for b in job.blocks.values(): b['status']='pending'
                    job.stats={};job.status='queued'
                    await app.manager._run(job)
                    self.assertEqual(len(calls),initial)
                    self.assertGreater(job.stats['cached'],0)
                    # Old saved jobs can still migrate layout in the owning PDF process.
                    job.layout_rev = 0
                    await app.manager.ensure_layout_current(job)
                    self.assertGreater(job.layout_rev, 0)
                    self.assertTrue(all(b.get('dst') for b in job.blocks.values() if b.get('status')=='done'))
                    response=await client.get('/api/jobs/'+jid+'/archive?light=true')
                    self.assertEqual(response.status_code,200,response.text[:100])
                    await app.SNAPSHOTS.flush()
                    self.assertTrue((job.dir/'job.json').exists())
                    # Opt-in streaming starts directly from the uploaded PDF.
                    with patch('yi.domain.llm.model_available', return_value=True):
                        auto = await client.post('/api/jobs', files={'file':('auto.pdf', pdf, 'application/pdf')},
                                                 data={'auto_translate':'true','model':'fast'})
                    self.assertEqual(auto.status_code, 200, auto.text)
                    streaming = app.manager.jobs[auto.json()['id']]
                    await asyncio.wait_for(streaming.task, 15)
                    self.assertEqual(streaming.status, 'done')
                    self.assertGreater(streaming.stats['cached'], 0)
                    self.assertTrue(list((app.DATA/'parse-cache').glob('*/page-001.json')))
                    # Stale event cursors request an authoritative snapshot.
                    events = await client.get('/api/jobs/'+jid+'/events?after=999999')
                    self.assertIn('resync', events.text)
                    await app.SNAPSHOTS.flush()
                    loaded=importlib.import_module('yi.application.jobs').JobManager()
                    try:
                        self.assertEqual(loaded.jobs[jid].status,'done')
                        self.assertEqual(len(loaded.jobs[jid].blocks),len(job.blocks))
                    finally:
                        await loaded.close()

