import asyncio
import contextlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from core import KernelRuntime, ModelRuntime
from core.pipeline import Pipeline, PipelineContext, FuncStage, Sink, AggregateStage, Packet
from core.scheduling import TranslationScheduler


class Backend:
    model_id = 'mock-v1'
    def __init__(self):
        self.calls = []
        self.active = self.peak = self.warms = 0
        self.fail = False
        self.delay = 0.015
    async def ensure_ready(self):
        self.warms += 1
    def split_chunks(self, text, max_len=650):
        return [text[i:i+max_len] for i in range(0,len(text),max_len)]
    async def translate_stream(self, text, target, terms, delta, *, context=None):
        self.calls.append(text)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            await delta('译' + text)
            if self.fail and text == 'B':
                self.fail = False
                raise RuntimeError('injected failure')
            return '译' + text
        finally:
            self.active -= 1


class Cache:
    def __init__(self): self.items = {}
    def make_key(self,*args): return repr(args)
    def get(self,key): return self.items.get(key)
    def put(self,key,src,dst,model): self.items[key] = dst


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_global_gate_cannot_be_bypassed_by_scheduler(self):
        b=Backend(); rt=KernelRuntime(b,max_concurrent_docs=4,max_inflight_requests=2)
        results=await asyncio.gather(*(rt.scheduler.translate_block({'id':str(i),'src':str(i)},'zh') for i in range(8)))
        self.assertTrue(all(not x.error for x in results))
        self.assertEqual(b.peak,2)
        self.assertEqual(b.warms,1)
        self.assertEqual(rt.stats()['requests']['calls'],8)

    async def test_dedup_stream_and_one_subscriber_cancellation(self):
        b=Backend(); b.delay=.05; rt=ModelRuntime(b,1)
        left=[];right=[]
        async def emit_left(p): left.append(p)
        async def emit_right(p): right.append(p)
        a=asyncio.create_task(rt.translate_stream('same','zh',[],emit_left))
        c=asyncio.create_task(rt.translate_stream('same','zh',[],emit_right))
        await asyncio.sleep(.01)
        a.cancel()
        await asyncio.gather(a,return_exceptions=True)
        self.assertEqual(await c,'译same')
        self.assertEqual(b.calls,['same'])
        self.assertEqual(''.join(right),'译same')
        self.assertEqual(rt.active,0)
        self.assertEqual(rt._flights,{})

    async def test_last_subscriber_cancels_actual_work(self):
        b=Backend();b.delay=10;rt=ModelRuntime(b,1)
        async def emit(p): pass
        task=asyncio.create_task(rt.translate_stream('long','zh',[],emit))
        await asyncio.sleep(.01)
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        self.assertEqual(b.active,0)
        self.assertEqual(rt.active,0)

    async def test_table_retry_keeps_successful_cells(self):
        b=Backend();b.fail=True;s=TranslationScheduler(b,cache=Cache())
        block={'id':'t','src':'table','kind':'table','status':'pending','table':{'cells':[
            dict(r=0,c=i,src=v,translate=True) for i,v in enumerate('AB')]}}
        self.assertTrue((await s.translate_block(block,'zh')).error)
        self.assertFalse((await s.translate_block(block,'zh',force=True)).error)
        self.assertEqual(b.calls,['A','B','B'])

    async def test_optional_cache_failure_keeps_translation(self):
        class Broken(Cache):
            def put(self,*a): raise OSError('disk full')
        s=TranslationScheduler(Backend(),cache=Broken())
        with self.assertLogs('core.scheduling',level='ERROR'):
            result=await s.translate_block({'id':'x','src':'x'},'zh')
        self.assertIsNone(result.error)
        self.assertEqual(result.dst,'译x')

    async def test_pipeline_async_source_overlap_order_and_backpressure(self):
        p=Pipeline();src=p.channel(1);out=p.channel(1);result=[];progress=[]
        async def produce():
            yield Packet('j',0,'zero')
            await asyncio.sleep(.03)
            progress.append('second-produced')
            yield Packet('j',1,'one')
        async def work(item,ctx):
            progress.append('translated-'+str(item.seq))
            return item
        async def finish(items,ctx): result.extend(x.seq for x in items)
        p.add(FuncStage('work',work,2),src,out)
        p.add(AggregateStage('aggregate',finish),out)
        await p.run(src,produce())
        self.assertLess(progress.index('translated-0'),progress.index('second-produced'))
        self.assertEqual(result,[0,1])
        self.assertLessEqual(src.stats()['peak'],1)

    async def test_pipeline_cancel_full_queue_has_no_deadlock(self):
        p=Pipeline();src=p.channel(1);out=p.channel(1);flag=False
        async def work(item,ctx):
            nonlocal flag
            await asyncio.sleep(.01);flag=True
            return item
        async def consume(item,ctx): pass
        p.add(FuncStage('work',work),src,out);p.sink(Sink('sink',consume),out)
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(p.run(src,range(20),PipelineContext(should_cancel=lambda:flag)),1)

    async def test_pipeline_failure_cancels_siblings(self):
        p=Pipeline();src=p.channel(1);out=p.channel(1)
        async def fail(x,ctx): raise RuntimeError('failure')
        async def consume(x,ctx): pass
        p.add(FuncStage('fail',fail),src,out);p.sink(Sink('sink',consume),out)
        with self.assertRaises(ExceptionGroup):
            await asyncio.wait_for(p.run(src,range(100)),1)

    async def test_aggregate_sorts_and_rejects_mixed_jobs(self):
        for jobs in [('j','j'),('a','b')]:
            p=Pipeline();src=p.channel(2);items=[]
            async def finish(pkts,ctx): items.extend(x.seq for x in pkts)
            p.add(AggregateStage('a',finish),src)
            run=p.run(src,[Packet(jobs[0],1,None),Packet(jobs[1],0,None)])
            if jobs[0] == jobs[1]:
                await run;self.assertEqual(items,[0,1])
            else:
                with self.assertRaises(ExceptionGroup): await run


class ImportTests(unittest.TestCase):
    def test_kernel_import_has_no_optional_dependencies_or_data_side_effects(self):
        code="import core.pipeline,sys; assert 'yi.domain.llm' not in sys.modules; assert 'yi.domain.docparse' not in sys.modules; assert 'pymupdf' not in sys.modules"
        subprocess.run([sys.executable,'-B','-c',code],check=True)



class RegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_registration_is_lazy_and_capabilities_share_instance(self):
        from core import RuntimeRegistry, RuntimeSpec
        count=[]; registry=RuntimeRegistry()
        def factory(): count.append(1);return Backend()
        registry.register(RuntimeSpec('shared',('translate','summary'),'v1',max_inflight=2),factory)
        self.assertEqual(count,[])
        self.assertIs(registry.resolve('translate'),registry.resolve('summary'))
        self.assertEqual(count,[1])
        await registry.close()

class CapabilityAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_binary_streams_share_the_same_request_budget(self):
        class Audio:
            model_id='audio-mock'
            async def ensure_ready(self): pass
            async def stream(self):
                await asyncio.sleep(.01)
                yield b'audio'
        runtime=ModelRuntime(Audio(),2)
        async def consume():
            async with runtime.request() as backend:
                return [chunk async for chunk in backend.stream()]
        self.assertEqual(await asyncio.gather(*(consume() for _ in range(6))),[[b'audio']]*6)
        self.assertEqual(runtime.peak,2)
        self.assertEqual(runtime.calls,6)
        await runtime.close()

if __name__ == '__main__': unittest.main()
