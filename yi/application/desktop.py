"""One desktop owner supervises the existing API and all of its child runtimes."""
from __future__ import annotations
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from yi.infra.paths import APP_ROOT, DATA, FROZEN
from yi.infra.platform_support import FileLock, ProcessGroup

log=logging.getLogger(__name__)
OPENER=urllib.request.build_opener(urllib.request.ProxyHandler({}))


def request_json(url, *, payload=None, token=None, timeout=2):
    headers={'Content-Type':'application/json'}
    if token: headers['X-Yi-Token']=token
    req=urllib.request.Request(url,data=json.dumps(payload).encode() if payload is not None else None,headers=headers)
    with OPENER.open(req,timeout=timeout) as response:
        return json.load(response)


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        return sock.getsockname()[1]


def instance_info():
    try:
        return json.loads((DATA/'state/desktop.json').read_text(encoding='utf-8'))
    except (OSError,ValueError):
        return None


def existing_action(action):
    state=instance_info()
    if not state: return False
    try:
        result=request_json(state['control_url']+'/'+action,payload={},token=state['token'])
        return result.get('ok',False)
    except Exception:
        return False


class DesktopHost:
    def __init__(self):
        self.process=None
        self.window=None
        self.tray=None
        self.stopping=False
        self._stop_lock=threading.RLock()
        self._quitting=False
        self.token=secrets.token_urlsafe(32)
        self.instance_id=secrets.token_hex(16)
        self.url='http://127.0.0.1:'+str(free_port())
        self.group=ProcessGroup()
        self.log_file=None
        self.control=None

    def start_backend(self):
        DATA.mkdir(parents=True,exist_ok=True)
        (DATA/'logs').mkdir(exist_ok=True)
        self.log_file=(DATA/'logs/backend.log').open('ab')
        cmd=[str(APP_ROOT/('yi.exe' if os.name=='nt' else 'yi'))] if FROZEN else [sys.executable,str(APP_ROOT/'yi'/'main.py')]
        cmd+=['serve','--port',self.url.rsplit(':',1)[1]]
        env=dict(os.environ,YI_DESKTOP_TOKEN=self.token,YI_INSTANCE_ID=self.instance_id)
        env.setdefault('LLAMA_URL','http://127.0.0.1:'+str(free_port()))
        self.process=subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=self.log_file,stderr=subprocess.STDOUT,
            env=env,cwd=str(APP_ROOT),creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0,
            start_new_session=os.name!='nt')
        try:
            self.group.attach(self.process)
            deadline=time.monotonic()+45
            while time.monotonic()<deadline:
                if self.process.poll() is not None:
                    raise RuntimeError('后台服务退出，请查看日志：'+str(DATA/'logs/backend.log'))
                try:
                    health=request_json(self.url+'/api/health')
                    if health.get('instance_id')==self.instance_id and health.get('ready'):
                        return
                except Exception:
                    pass
                time.sleep(.15)
            raise RuntimeError('后台启动超时，请查看日志：'+str(DATA/'logs/backend.log'))
        except BaseException:
            self.stop()
            raise

    def start_control(self):
        host=self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                if not secrets.compare_digest(self.headers.get('X-Yi-Token',''),host.token):
                    self.send_error(403);return
                if self.path=='/activate':
                    if host.window:
                        host.window.show();host.window.restore()
                elif self.path=='/quit':
                    threading.Thread(target=host.quit,daemon=True).start()
                else:
                    self.send_error(404);return
                value=b'{"ok":true}'
                self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(value)));self.end_headers();self.wfile.write(value)
            def log_message(self,*args): pass
        self.control=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=self.control.serve_forever,daemon=True).start()
        path=DATA/'state/desktop.json';path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps(dict(url=self.url,control_url='http://127.0.0.1:'+str(self.control.server_port),token=self.token,pid=os.getpid())),encoding='utf-8')
        if os.name!='nt': path.chmod(0o600)

    def stop(self):
        with self._stop_lock:
            self._stop()

    def _stop(self):
        if self.stopping: return
        self.stopping=True
        if self.process and self.process.poll() is None:
            try:
                request_json(self.url+'/api/system/shutdown',payload={},token=self.token)
                self.process.wait(timeout=20)
            except Exception:
                import psutil
                try:
                    parent=psutil.Process(self.process.pid)
                    children=parent.children(recursive=True)
                    parent.terminate()
                    _,alive=psutil.wait_procs([parent]+children,timeout=3)
                    for process in alive:
                        try: process.kill()
                        except psutil.Error: pass
                except psutil.Error: pass
        self.group.close()
        if self.log_file: self.log_file.close()
        if self.control:
            self.control.shutdown();self.control.server_close()
        try: (DATA/'state/desktop.json').unlink()
        except FileNotFoundError: pass

    def quit(self):
        self._quitting=True
        if self.tray: self.tray.stop()
        if self.window: self.window.destroy()
        self.stop()

    def start_tray(self):
        if os.name != 'nt':
            return
        try:
            import pystray
            from PIL import Image, ImageDraw
            icon=Image.new('RGB',(64,64),'#2563eb')
            ImageDraw.Draw(icon).text((20,17),'Y',fill='white',stroke_width=1)
            def show(*args):
                self.window.show();self.window.restore()
            self.tray=pystray.Icon('Yi',icon,'译阅',menu=pystray.Menu(
                pystray.MenuItem('打开译阅',show,default=True),
                pystray.MenuItem('退出译阅',lambda *_: self.quit())))
            self.tray.run_detached()
        except Exception:
            self.tray=None
            log.exception('托盘不可用，关闭窗口将正常退出')

    def run(self,smoke_gui=False):
        import webview
        host=self
        class API:
            def select_model(self):
                chosen=host.window.create_file_dialog(webview.FileDialog.OPEN,file_types=('GGUF model (*.gguf)',))
                if not chosen: return None
                from yi.domain.model_manager import import_model
                return import_model(chosen[0])
            def settings(self):
                return {'data_dir':str(DATA)}
            def quit(self):
                threading.Thread(target=host.quit,daemon=True).start()
        self.window=webview.create_window('译阅',html='<html lang="zh"><meta charset="utf-8"><body style="font:18px sans-serif;padding:40px;background:#f7f8fa"><h2>译阅</h2><p>正在启动，请稍候…</p></body></html>',js_api=API(),width=1280,height=860,min_size=(900,600),text_select=True)
        self.window.events.closed+=self.stop
        def closing():
            if self.tray is not None and not self._quitting:
                self.window.hide()
                return False
        self.window.events.closing+=closing

        def ready():
            try:
                self.start_backend()
                self.window.load_url(self.url+'/setup')
                if not smoke_gui: self.start_tray()
            except Exception as error:
                log.exception('桌面启动失败')
                self.window.evaluate_js('document.body.textContent='+json.dumps(str(error)))
        verified=threading.Event()
        timer=None
        if smoke_gui:
            def loaded():
                if (self.window.get_current_url() or '').startswith(self.url):
                    if self.window.evaluate_js('document.title')=='译阅 · 准备开始':
                        verified.set()
                        threading.Timer(.3,self.quit).start()
            self.window.events.loaded+=loaded
            timer=threading.Timer(50,self.quit);timer.daemon=True;timer.start()
        webview.settings['ALLOW_DOWNLOADS']=True
        webview.start(ready,gui='edgechromium' if os.name=='nt' else None,private_mode=False,
                      storage_path=str(DATA/'webview'))
        if timer: timer.cancel()
        if smoke_gui and not verified.is_set(): raise RuntimeError('桌面窗口未完成页面加载')


def launch(*, browser=False, headless=False, smoke_gui=False):
    DATA.mkdir(parents=True,exist_ok=True)
    lock=FileLock(DATA/'desktop.lock')
    if not lock.acquire():
        if existing_action('activate'): return 0
        raise RuntimeError('译阅正在启动，请稍后再试')
    host=DesktopHost()
    try:
        host.start_control()
        if browser or headless:
            host.start_backend()
            if browser:
                import webbrowser
                webbrowser.open(host.url+'/setup')
            while host.process.poll() is None: time.sleep(.3)
        else:
            host.run(smoke_gui=smoke_gui)
    except KeyboardInterrupt:
        pass
    finally:
        host.stop();lock.release()
    return 0

