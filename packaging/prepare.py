"""Prepare verified native assets; invoke with the build Python on Windows.

The application never downloads executable code from this build helper.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import urllib.request
import zipfile
import tarfile

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
ASSETS=ROOT/'build-assets'

# Public GitHub-release proxies usable from mainland networks.  Every download
# is still verified against the SHA256 in engines.lock.json, so a proxy is only
# a transport, never a trust boundary.  Override with YI_ENGINE_MIRRORS
# (comma-separated URL prefixes); set YI_ENGINE_MIRRORS=direct for github.com only.
DEFAULT_ENGINE_MIRRORS=('https://gh-proxy.com/','https://ghfast.top/','https://ghproxy.net/')


def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        while value:=f.read(8*1024*1024): h.update(value)
    return h.hexdigest()


def fetch(url,dest,expected=None,*,optional=False):
    """Single-source download for small auxiliary files.

    With ``optional=True`` a failure only warns instead of aborting the build,
    so a blocked raw.githubusercontent.com / huggingface.co cannot stop packaging.
    """
    dest.parent.mkdir(parents=True,exist_ok=True)
    if dest.exists() and (expected is None or digest(dest)==expected): return dest
    part=dest.with_suffix(dest.suffix+'.part')
    print('Downloading',dest.name,flush=True)
    try:
        with urllib.request.urlopen(url,timeout=90) as source,part.open('wb') as out:
            shutil.copyfileobj(source,out,1024*1024)
        if expected and digest(part)!=expected: raise ValueError('Checksum mismatch: '+dest.name)
        part.replace(dest)
        return dest
    except Exception as error:
        part.unlink(missing_ok=True)
        if optional:
            print('WARN: 可选资源下载失败，已跳过：',dest.name,repr(error),flush=True)
            return None
        raise


def engine_urls(item):
    """Ordered (name, url) candidates: env mirrors, built-in proxies, GitHub."""
    raw=os.environ.get('YI_ENGINE_MIRRORS')
    if raw is None:
        prefixes=list(DEFAULT_ENGINE_MIRRORS)
    elif raw.strip().lower()=='direct':
        prefixes=[]
    else:
        prefixes=[p.strip() for p in raw.split(',') if p.strip()]
    candidates=[(f'mirror {p}',p.rstrip('/')+'/'+item['url']) for p in prefixes]
    candidates.append(('github',item['url']))
    return candidates


def extract_engine(archive,dest):
    dest.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(archive) as z:
        for item in z.infolist():
            if item.is_dir(): continue
            name=Path(item.filename.replace('\\','/')).name
            if not name: continue
            # Release bundles sometimes have a top-level build folder. Flatten
            # executables/libraries together; never extract untrusted paths.
            if Path(name).suffix.lower() in ('.exe','.dll','.txt','.json') or name.lower().startswith(('license','copying','notice')):
                with z.open(item) as src,(dest/name).open('wb') as out:
                    shutil.copyfileobj(src,out)


def extract_linux_engine(archive,dest):
    dest.mkdir(parents=True,exist_ok=True)
    with tarfile.open(archive) as tar:
        files={Path(m.name).name:m for m in tar.getmembers() if m.isfile()}
        for name,item in files.items():
            if name=='llama-server' or '.so' in name:
                with tar.extractfile(item) as src,(dest/name).open('wb') as out:
                    shutil.copyfileobj(src,out)
                (dest/name).chmod(0o755)
        # Preserve library aliases but reject links outside the extracted directory.
        for member in tar.getmembers():
            if member.issym() and '.so' in member.name:
                name=Path(member.name).name;target=Path(member.linkname).name
                if (dest/target).is_file() and not (dest/name).exists():
                    (dest/name).symlink_to(target)


def _keep_engine_file(path, exe=''):
    # The server binary itself has no extension on Linux (llama-server), so an
    # extension-only filter would drop it.  Always keep the main executable.
    return (path.name == exe
            or path.suffix.lower() in ('.exe','.dll','.so','.txt','.json')
            or path.name.lower().startswith(('license','copying','notice')))


def prepare_engine(engine,items,dest):
    """Prefer an already-installed engine (runtime auto-download or manual copy),
    otherwise download through mirrors with resume and extract into build-assets."""
    exe='llama-server.exe' if sys.platform=='win32' else 'llama-server'
    if (dest/exe).is_file():
        print('Reuse prepared engine:',dest,flush=True)
        return
    from yi.infra.paths import DATA,APP_ROOT
    candidates=[DATA/'runtimes'/engine,APP_ROOT/'runtimes'/engine,
                ROOT/'data'/'runtimes'/engine,ROOT/'runtimes'/engine]
    seen=set()
    for candidate in candidates:
        resolved=candidate.resolve()
        if resolved in seen or resolved==dest.resolve(): continue
        seen.add(resolved)
        if not (candidate/exe).is_file(): continue
        dest.mkdir(parents=True,exist_ok=True)
        copied=0
        for f in candidate.iterdir():
            if f.is_file() and _keep_engine_file(f,exe):
                shutil.copy2(f,dest/f.name)
                if os.name!='nt': (dest/f.name).chmod(0o755)
                copied+=1
        if (dest/exe).is_file():
            print('Reused local engine from:',candidate,'(',copied,'files )',flush=True)
            return
    from yi.infra.downloads import download
    cache=ASSETS/'downloads';cache.mkdir(parents=True,exist_ok=True)
    for item in items:
        archive=cache/item['filename']
        if not (archive.exists() and digest(archive)==item['sha256']):
            download(engine_urls(item),archive,int(item['bytes']),item['sha256'],label='引擎')
        if sys.platform=='win32':
            extract_engine(archive,dest)
        else:
            extract_linux_engine(archive,dest)
    if not (dest/exe).is_file():
        raise RuntimeError('Missing '+exe+' in '+str(dest))


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--cuda',action='store_true')
    p.add_argument('--model',action='store_true',help='include the standard translation model')
    p.add_argument('--webview',action='store_true',help='include the offline WebView2 installer')
    p.add_argument('--ocr',action='store_true')
    args=p.parse_args()
    ASSETS.mkdir(exist_ok=True)
    if args.ocr:
        from rapidocr.utils.download_models import download_models
        download_models()
    if sys.platform=='win32':
        lock=json.loads((ROOT/'packaging/engines.lock.json').read_text(encoding='utf-8'))
        for engine,items in lock['engines'].items():
            if engine=='llama-cuda' and not args.cuda: continue
            prepare_engine(engine,items,ASSETS/'runtimes'/engine)
    if sys.platform=='linux':
        lock=json.loads((ROOT/'packaging/engines.lock.json').read_text(encoding='utf-8'))
        item=lock['linux_cpu']
        prepare_engine('llama-cpu',[item],ASSETS/'runtimes/llama-cpu')
    license_path=ASSETS/'licenses/llama.cpp-LICENSE'
    fetch('https://raw.githubusercontent.com/ggml-org/llama.cpp/b13368/LICENSE',license_path,optional=True)
    if args.model:
        from yi.infra.downloads import download
        from yi.domain.model_manager import catalog,verify_file,sources
        model=catalog()['fast'];dest=ASSETS/'models'/model['subdir']/model['filename']
        if not (dest.exists() and verify_file(dest,model)):
            download(sources(model),dest,model['bytes'],model['sha256'],label='模型')
        if not verify_file(dest,model): raise RuntimeError('Standard model verification failed')
        fetch('https://huggingface.co/tencent/Hy-MT3-1.8B-GGUF/raw/main/LICENSE.txt',
              dest.parent/'LICENSE.txt',optional=True)
    if args.webview:
        fetch('https://go.microsoft.com/fwlink/?linkid=2124701',
              ASSETS/'prerequisites/MicrosoftEdgeWebView2RuntimeInstallerX64.exe',optional=True)
    manifest={str(p.relative_to(ASSETS)):{'sha256':digest(p),'bytes':p.stat().st_size}
              for p in ASSETS.rglob('*') if p.is_file() and 'downloads' not in p.parts and p.name!='assets.json'}
    (ASSETS/'assets.json').write_text(json.dumps(manifest,indent=2)+'\n')
    print('Prepared',len(manifest),'assets')

if __name__=='__main__': main()

