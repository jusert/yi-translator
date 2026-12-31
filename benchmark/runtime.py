"""Deterministic scheduling benchmark; this measures mock work, not GPU tokens/s."""
import asyncio
import json
from pathlib import Path
import sys
import time
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from core import KernelRuntime
from core.scheduling import TranslationScheduler

class Engine:
    model_id='simulated-2-slots'
    def __init__(self): self.slots=asyncio.Semaphore(2);self.calls=0
    async def ensure_ready(self):pass
    def split_chunks(self,text,max_len=650):return [text]
    async def translate_stream(self,text,target,terms,delta,**kwargs):
        async with self.slots:
            self.calls+=1;await asyncio.sleep(.02)
            await delta('translated '+text);return 'translated '+text

async def one(shared):
    engine=Engine()
    scheduler=KernelRuntime(engine,max_inflight_requests=2).scheduler if shared else TranslationScheduler(engine)
    start=time.perf_counter()
    result=await asyncio.gather(*(scheduler.translate_block({'id':str(i),'src':'paragraph '+str(i%4)},'zh') for i in range(32)))
    assert all(not r.error for r in result)
    return {'requests':len(result),'backend_calls':engine.calls,'seconds':round(time.perf_counter()-start,4)}

async def main():
    print(json.dumps({'type':'mock scheduling benchmark','baseline':await one(False),'shared_runtime':await one(True)},indent=2))
if __name__=='__main__':asyncio.run(main())
