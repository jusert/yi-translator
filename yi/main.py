"""Shared source/frozen entry: desktop by default, serve for a supervised backend."""
from __future__ import annotations
import multiprocessing
import os
import sys
from pathlib import Path

# Direct source execution (`python yi/main.py ...`) puts yi/ on sys.path instead
# of the project root.  Restore the project root so absolute `yi.*` imports work.
if not getattr(sys, 'frozen', False) and __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv=None):
    argv=list(sys.argv[1:] if argv is None else argv)
    from yi.infra.paths import DATA
    DATA.mkdir(parents=True,exist_ok=True)
    if sys.stdout is None or sys.stderr is None:
        (DATA/'logs').mkdir(exist_ok=True)
        stream=(DATA/'logs/desktop.log').open('a',encoding='utf-8',buffering=1)
        if sys.stdout is None: sys.stdout=stream
        if sys.stderr is None: sys.stderr=stream
    # Windows console/pipe streams default to GBK.  Parsed/OCR text may contain
    # non-GBK characters (including lone surrogates from JSON), which would raise
    # UnicodeEncodeError and crash a background child mid-smoke-test.  Force UTF-8
    # with backslashreplace so every subcommand can print any text safely.
    for _stream in (sys.stdout, sys.stderr):
        if _stream is not None and hasattr(_stream, 'reconfigure'):
            try:
                _stream.reconfigure(encoding='utf-8', errors='backslashreplace')
            except (ValueError, OSError):
                pass
    import logging
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    action=argv[0] if argv else 'desktop'
    if action=='serve':
        import argparse
        parser=argparse.ArgumentParser(prog='yi serve')
        parser.add_argument('--host',default=os.environ.get('HOST','127.0.0.1'))
        parser.add_argument('--port',type=int,default=int(os.environ.get('PORT','8000')))
        args=parser.parse_args(argv[1:])
        from yi.domain.model_manager import discover_bundled
        discover_bundled()
        import uvicorn
        from yi.application.app import app
        server=uvicorn.Server(uvicorn.Config(app,host=args.host,port=args.port,
                                            loop='asyncio',http='h11',workers=1))
        app.state.request_shutdown=lambda: setattr(server,'should_exit',True)
        server.run()
        return 0
    if action=='desktop':
        from yi.application.desktop import launch
        return launch(browser='--browser' in argv,headless='--headless' in argv,smoke_gui='--smoke-gui' in argv)
    if action=='self-test':
        from yi.application.selftest import main as check
        return check(argv[1:])
    if action=='stop':
        from yi.application.desktop import existing_action
        if not existing_action('quit'): return 1
        import time
        deadline=time.monotonic()+35
        while (DATA/'state/desktop.json').exists() and time.monotonic()<deadline:
            time.sleep(.1)
        return 0 if not (DATA/'state/desktop.json').exists() else 1
    if action=='model' and len(argv)>1 and argv[1] in ('install','import'):
        import argparse,json
        from yi.domain.model_manager import install_model,import_model
        parser=argparse.ArgumentParser(prog='yi model '+argv[1]);parser.add_argument('value')
        if argv[1]=='import':
            parser.add_argument('--mode',default='fast',help='注册的模型 ID（默认 fast，也可指定自定义名称）')
        args=parser.parse_args(argv[2:])
        result=install_model(args.value) if argv[1]=='install' else import_model(args.value,mode=args.mode)
        try:
            from yi.application.desktop import instance_info,request_json
            instance=instance_info()
            if instance: result['applied']=request_json(instance['url']+'/api/models/reload',payload={})['applied']
        except Exception:
            result['applied']=False
        print(json.dumps(result,ensure_ascii=False,indent=2));return 0
    if not os.environ.get('YI_URL'):
        from yi.application.desktop import instance_info
        state=instance_info()
        if state: os.environ['YI_URL']=state['url']
    from yi.application.cli import main as cli_main
    return cli_main(argv)


if __name__=='__main__':
    multiprocessing.freeze_support()
    try:
        raise SystemExit(main())
    except Exception as error:
        import logging
        logging.exception('译阅启动失败')
        # Headless/serve/self-test/stop are automated (smoke test, supervisor):
        # a modal MessageBox would block the pipeline waiting for a click.  Only
        # show it for an interactive desktop launch.
        args = sys.argv[1:]
        # Only a real interactive desktop launch benefits from a modal box.
        # Every other subcommand (upload/status/model/serve/stop/self-test,
        # headless or smoke-gui) is automated and must stay non-blocking.
        _interactive = (not args or args[0] == 'desktop') and \
                       '--headless' not in args and '--smoke-gui' not in args
        if (getattr(sys,'frozen',False) and sys.platform=='win32' and _interactive):
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,str(error),'译阅',0x10)
        raise

