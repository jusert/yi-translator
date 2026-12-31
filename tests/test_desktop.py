import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

class DesktopTests(unittest.TestCase):
    def test_source_supervisor_start_activate_and_stop(self):
        code='''
import os,time
from yi.application.desktop import DesktopHost,existing_action,request_json
host=DesktopHost()
try:
 host.start_control();host.start_backend()
 assert request_json(host.url+'/api/health')['instance_id']==host.instance_id
 assert existing_action('activate')
 print('desktop lifecycle passed',flush=True)
finally:
 host.stop()
assert host.process.poll() is not None
'''
        with tempfile.TemporaryDirectory(prefix='yi-desktop-test-') as d:
            env=dict(os.environ,DOC_TRANSLATOR_DATA_DIR=d,YI_WARM='0')
            result=subprocess.run([sys.executable,'-B','-c',code],env=env,capture_output=True,text=True,timeout=35)
            self.assertEqual(result.returncode,0,result.stderr+result.stdout)
            self.assertFalse((Path(d)/'state/desktop.json').exists())

    def test_model_import_and_bundle_discovery(self):
        code='''
from pathlib import Path
import json,os
from yi.domain.model_manager import import_model,discover_bundled
from yi.infra.paths import DATA
p=DATA/'中文 model.gguf';p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b'GGUFfixture')
assert import_model(p)['status']=='installed'
assert json.loads((DATA/'config.json').read_text(encoding='utf-8'))['models']['fast']==str(p)
'''
        with tempfile.TemporaryDirectory(prefix='yi-model-test-') as d:
            result=subprocess.run([sys.executable,'-B','-c',code],env=dict(os.environ,DOC_TRANSLATOR_DATA_DIR=d),capture_output=True,text=True,timeout=5)
            self.assertEqual(result.returncode,0,result.stderr)


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_resumable_parses_skips_active_parse_tasks(self):
        from types import SimpleNamespace
        from yi.application.jobs import JobManager

        gate = asyncio.Event()
        active = asyncio.create_task(gate.wait())
        idle = SimpleNamespace(status='parsing', task=None)
        running = SimpleNamespace(status='parsing', task=active)
        done = SimpleNamespace(status='parsing', task=asyncio.create_task(asyncio.sleep(0)))
        await asyncio.sleep(0)
        manager = object.__new__(JobManager)
        manager.jobs = {'idle': idle, 'running': running, 'done': done}
        try:
            self.assertEqual(JobManager.resumable_parses(manager), [idle])
        finally:
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)

