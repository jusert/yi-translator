"""Explicit isolated local-model smoke check; does not touch existing services/data."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--model',required=True);parser.add_argument('--engine',required=True)
    parser.add_argument('--device',choices=['cpu','gpu'],default='cpu');parser.add_argument('--out',required=True)
    args=parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='yi-live-model-') as folder:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        os.environ.update(DOC_TRANSLATOR_DATA_DIR=folder,DOC_TRANSLATOR_MODEL=str(Path(args.model).resolve()),
            LLAMA_BIN=str(Path(args.engine).resolve()),LLAMA_URL=f'http://127.0.0.1:{port}',
            DOC_TRANSLATOR_DEVICE=args.device,LLAMA_THREADS='4',LLAMA_PARALLEL='2',LLAMA_CTX='4096')
        from yi.domain import llm
        from core import KernelRuntime,LlmBackend,LlmCache
        async def run():
            runtime=KernelRuntime(LlmBackend(),cache=LlmCache(),max_inflight_requests=2)
            try:
                before=time.perf_counter();await runtime.ensure_ready();warm=time.perf_counter()-before
                before=time.perf_counter()
                results=await asyncio.gather(*(runtime.scheduler.translate_block({'id':str(i),'src':'The experiment compares two methods on the same dataset.'},'zh') for i in range(4)))
                if any(r.error for r in results): raise RuntimeError([r.error for r in results])
                elapsed=time.perf_counter()-before
                first=runtime.backend.calls
                cached=await runtime.scheduler.translate_block({'id':'cached','src':'The experiment compares two methods on the same dataset.'},'zh')
                if not cached.cached or runtime.backend.calls!=first: raise RuntimeError('cache reuse failed')
                if llm.LLAMA_LOG.exists():
                    Path(args.out).with_suffix('.log').write_text(llm.LLAMA_LOG.read_text(errors='replace'))
                return dict(ok=True,requested_device=args.device,actual_gpu=llm.server_status()['gpu'],
                    warm_seconds=round(warm,3),four_identical_requests_seconds=round(elapsed,3),
                    backend_calls=first,translation=results[0].dst,cache_reused=True)
            finally:
                await runtime.backend.close()
                await asyncio.to_thread(llm.stop_server)
                await llm.close_client();await asyncio.to_thread(llm.close_cache)
        try:
            result=asyncio.run(run())
        except BaseException:
            log=Path(folder)/f'llama-server-{port}.log'
            if log.exists(): print(log.read_text(errors='replace')[-5000:],file=sys.stderr)
            raise
        Path(args.out).write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':main()
