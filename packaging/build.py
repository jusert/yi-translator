"""Build a target-platform directory and Windows installer from locked assets."""
from __future__ import annotations
import argparse
from importlib import metadata
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys

ROOT=Path(__file__).resolve().parent.parent


def main():
    p=argparse.ArgumentParser();p.add_argument('--installer',action='store_true');p.add_argument('--iscc');p.add_argument('--offline',action='store_true')
    args=p.parse_args();assets=ROOT/'build-assets'
    if args.offline:
        from importlib.util import spec_from_file_location,module_from_spec
        spec=spec_from_file_location('asset_prepare',ROOT/'packaging/prepare.py');helper=module_from_spec(spec);spec.loader.exec_module(helper)
        sys.path.insert(0,str(ROOT))
        from yi.domain.model_manager import catalog
        item=catalog()['fast'];weight=assets/'models'/item['subdir']/item['filename']
        if not weight.exists() or helper.digest(weight)!=item['sha256']:
            raise SystemExit('Run packaging/prepare.py --model first; offline builds require verified weights')
    if sys.platform=='win32' and not (assets/'runtimes/llama-cpu/llama-server.exe').exists():
        raise SystemExit('Run packaging/prepare.py first; CPU engine is mandatory')
    subprocess.run([sys.executable,'-m','PyInstaller','--noconfirm','--clean',str(ROOT/'packaging/yi.spec'),
                    '--distpath',str(ROOT/'dist'),'--workpath',str(ROOT/'build/pyinstaller')],cwd=ROOT,check=True)
    out=ROOT/'dist/Yi'
    for name in ('runtimes','models','prerequisites','licenses'):
        if name == 'models' and not args.offline: continue
        if (assets/name).exists(): shutil.copytree(assets/name,out/name,dirs_exist_ok=True,symlinks=True)
    if (assets/'assets.json').exists(): shutil.copy2(assets/'assets.json',out/'assets.json')
    for document in ('README.md',):
        if (ROOT/document).exists(): shutil.copy2(ROOT/document,out/document)
    if (ROOT/'docs').exists(): shutil.copytree(ROOT/'docs',out/'docs',dirs_exist_ok=True)
    notices=out/'licenses';notices.mkdir(exist_ok=True)
    entries=[]
    for dist in metadata.distributions():
        name=dist.metadata['Name'];entries.append({'name':name,'version':dist.version,
            'license':dist.metadata.get('License-Expression') or dist.metadata.get('License') or 'See included upstream notices'})
        for file in dist.files or []:
            if any(x.lower() in ('licenses','license','license.txt','copying','notice') for x in file.parts):
                src=Path(dist.locate_file(file))
                if src.is_file():
                    dest=notices/name/Path(*file.parts[-2:]);dest.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(src,dest)
    (notices/'dependencies.json').write_text(json.dumps(entries,ensure_ascii=False,indent=2))
    manifest={'app_version':'0.2.0','platform':platform.platform(),'python':platform.python_version(),
              'offline':args.offline,'models_bundled':(out/'models').exists()}
    (out/'release.json').write_text(json.dumps(manifest,indent=2))
    if sys.platform!='win32':
        shutil.make_archive(str(ROOT/'dist/Yi-linux-x64-0.2.0'),'gztar',ROOT/'dist','Yi')
    if args.installer:
        if sys.platform!='win32': raise SystemExit('Windows installers must be built on Windows')
        if not (out/'prerequisites/MicrosoftEdgeWebView2RuntimeInstallerX64.exe').exists():
            raise SystemExit('Run packaging/prepare.py --webview first')
        iscc=args.iscc or shutil.which('ISCC.exe') or r'C:\Program Files (x86)\Inno Setup 6\ISCC.exe'
        subprocess.run([iscc,str(ROOT/'packaging/yi.iss')],cwd=ROOT,check=True)
    print('Built:',out)

if __name__=='__main__': main()

