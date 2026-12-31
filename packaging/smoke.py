"""Exercise the frozen supervisor + API + CLI, without loading a real LLM."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request

OPENER=urllib.request.build_opener(urllib.request.ProxyHandler({}))


def get(url):
    with OPENER.open(url,timeout=2) as response: return json.load(response)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--exe',required=True);parser.add_argument('--pdf',required=True)
    args=parser.parse_args();exe=Path(args.exe).resolve();pdf=Path(args.pdf).resolve()
    # This script is launched from a Windows cmd/pipe whose default encoding is
    # GBK.  Reading a UTF-8 log with the default codec raises UnicodeDecodeError;
    # force UTF-8 everywhere so the smoke test reports the real failure.
    for stream in (sys.stdout,sys.stderr):
        if stream is not None and hasattr(stream,'reconfigure'):
            try: stream.reconfigure(encoding='utf-8',errors='backslashreplace')
            except (ValueError,OSError): pass
    with tempfile.TemporaryDirectory(prefix='yi-发行测试-') as folder:
        env=dict(os.environ,DOC_TRANSLATOR_DATA_DIR=folder,YI_WARM='0')
        log_path=Path(folder)/'supervisor.log'
        with log_path.open('wb') as log:
            process=subprocess.Popen([str(exe),'desktop','--headless'],env=env,stdout=log,stderr=subprocess.STDOUT)
            try:
                deadline=time.monotonic()+40;state=None
                while time.monotonic()<deadline:
                    if process.poll() is not None: raise RuntimeError(log_path.read_text(encoding='utf-8',errors='replace'))
                    try:
                        state=json.loads((Path(folder)/'state/desktop.json').read_text(encoding='utf-8'))
                        if get(state['url']+'/api/health')['ready']: break
                    except (OSError,ValueError): pass
                    time.sleep(.15)
                else: raise RuntimeError('Frozen backend did not become ready')
                command=[str(exe),'upload',str(pdf),'--quiet','--json']
                # Existing CLI accepts --json and returns as soon as upload is registered.
                response=subprocess.run(command,env=env,capture_output=True,text=True,encoding='utf-8',timeout=30)
                if response.returncode!=0: raise RuntimeError(response.stderr+response.stdout)
                jobs=get(state['url']+'/api/jobs')['jobs']
                job_id=jobs[0]['id']
                deadline=time.monotonic()+30
                while time.monotonic()<deadline:
                    snap=get(state['url']+'/api/jobs/'+job_id)
                    if snap['status']=='parsed': break
                    if snap['status']=='error': raise RuntimeError(snap['error'])
                    time.sleep(.1)
                else: raise RuntimeError('Frozen PDF worker did not finish')
                response=subprocess.run([str(exe),'status','--json'],env=env,capture_output=True,text=True,encoding='utf-8',timeout=10)
                if response.returncode!=0: raise RuntimeError(response.stderr)
                subprocess.run([str(exe),'stop'],env=env,check=True,timeout=30)
                process.wait(timeout=30)
                if process.returncode!=0: raise RuntimeError(log_path.read_text(encoding='utf-8',errors='replace'))
                print(json.dumps({'ok':True,'parsed_blocks':len(snap['blocks']),'desktop_supervisor':'passed','cli':'passed'}))
            finally:
                if process.poll() is None:
                    subprocess.run([str(exe),'stop'],env=env,timeout=30)
                    try: process.wait(timeout=30)
                    except subprocess.TimeoutExpired: process.kill();process.wait()

if __name__=='__main__':main()
