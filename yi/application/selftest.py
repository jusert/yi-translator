"""Functional checks for source and frozen distributions; never calls real models."""
import argparse
import asyncio
import json
from pathlib import Path
from core.parse_runtime import ParseRuntime
from core import KernelRuntime


async def run_checks(args):
    parser=ParseRuntime(1)
    result={'pdf':{},'model':'mock'}
    try:
        for label,path in [('text',args.pdf),('scan',args.scan)]:
            if not path: continue
            count=await parser.page_count(path)
            meta,blocks=await parser.parse_page(path,0,args.out)
            if not blocks: raise RuntimeError(label+' PDF did not produce blocks')
            if label=='scan' and not meta['ocr']: raise RuntimeError('OCR did not activate')
            result['pdf'][label]=dict(pages=count,blocks=len(blocks),ocr=meta['ocr'])
        class Backend:
            model_id='smoke'
            async def ensure_ready(self): pass
            def split_chunks(self,text,max_len=650): return [text]
            async def translate_stream(self,text,target,terms,delta,**kwargs):
                await delta('translated');return 'translated'
        runtime=KernelRuntime(Backend(),max_inflight_requests=1)
        value=await runtime.scheduler.translate_block({'id':'s','src':'smoke'},'zh')
        if value.error or value.dst!='translated': raise RuntimeError('translation kernel failed')
        await runtime.backend.close()
        result['ok']=True
        return result
    finally:
        await parser.close()


def main(argv):
    p=argparse.ArgumentParser();p.add_argument('--pdf');p.add_argument('--scan');p.add_argument('--out',required=True)
    args=p.parse_args(argv);Path(args.out).mkdir(parents=True,exist_ok=True)
    print(json.dumps(asyncio.run(run_checks(args)),ensure_ascii=False))
    return 0

