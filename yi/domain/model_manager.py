"""Managed model acquisition. No pip, shell script or manual JSON editing in the UI."""
from __future__ import annotations
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
from yi.infra.downloads import download
from yi.infra.platform_support import FileLock
from yi.infra.paths import APP_ROOT, RESOURCE_ROOT, DATA, model_root


def catalog():
    return json.loads((RESOURCE_ROOT/'packaging/catalog.json').read_text(encoding='utf-8'))['models']


def sources(entry):
    """Ordered (name, url) candidates; ModelScope/hf-mirror first by default for mainland networks."""
    mirrors = entry.get('mirrors') or {}
    choice = (os.environ.get('YI_MODEL_MIRROR') or 'auto').strip().lower()
    if choice in ('', 'auto'):
        candidates = [(name, mirrors[name]) for name in ('modelscope', 'hf-mirror') if mirrors.get(name)]
        candidates.append(('huggingface', entry['url']))
        return candidates
    if choice in ('huggingface', 'hf'):
        return [('huggingface', entry['url'])]
    if choice in mirrors:
        return [(choice, mirrors[choice])]
    raise ValueError(f'未知模型下载源：{choice}（可选 auto / modelscope / hf-mirror / huggingface）')


def _write_model_setting(mode,path,revision=None):
    # This lock is also used by downloads/imports from a separate CLI process.
    with FileLock(DATA/'config-write.lock'):
        config=DATA/'config.json'
        value=json.loads(config.read_text(encoding='utf-8')) if config.exists() else {}
        value.setdefault('models',{})[mode]=str(Path(path).resolve())
        if revision: value.setdefault('model_revisions',{})[mode]=revision
        tmp=config.with_suffix('.json.tmp');tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8');tmp.replace(config)


def import_model(path,mode='fast'):
    if mode not in catalog() and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', str(mode or '')):
        raise ValueError('未知或无效的模型 ID（仅支持字母、数字、点、下划线和短横线）')
    path=Path(path).expanduser().resolve()
    if not path.is_file() or path.suffix.lower()!='.gguf': raise ValueError('请选择 GGUF 模型文件')
    with path.open('rb') as f:
        if f.read(4)!=b'GGUF': raise ValueError('文件不是有效的 GGUF 模型')
    _write_model_setting(mode,path,file_digest(path))
    return dict(mode=mode,path=str(path),status='installed')


def discover_bundled():
    entries=catalog()
    config=DATA/'config.json'
    values=json.loads(config.read_text(encoding='utf-8')) if config.exists() else {}
    for mode,entry in entries.items():
        configured=values.get('models',{}).get(mode)
        if configured and Path(configured).exists(): continue
        for root in (model_root(),APP_ROOT/'models',RESOURCE_ROOT/'models'):
            candidate=root/entry['subdir']/entry['filename']
            if candidate.is_file():
                _write_model_setting(mode,candidate,entry["sha256"])
                break


def install_model(mode,progress=None,cancel_event=None):
    entry=catalog().get(mode)
    if entry is None: raise ValueError('未知模型档位')
    folder=model_root()/entry['subdir'];folder.mkdir(parents=True,exist_ok=True)
    final=folder/entry['filename'];part=final.with_suffix(final.suffix+'.part')
    with FileLock(folder/(entry['filename']+'.lock')):
        if final.exists():
            # A filename/size alone does not establish download integrity.
            if verify_file(final,entry):
                _write_model_setting(mode,final,entry["sha256"])
                return dict(mode=mode,path=str(final),status='installed')
            raise ValueError('已有模型校验失败，请通过设置选择其他文件或移走损坏文件后重试')
        offset=part.stat().st_size if part.exists() else 0
        if offset>entry['bytes']: raise ValueError('未完成的下载大小异常，请移走 .part 后重试')
        if shutil.disk_usage(folder).free < entry['bytes']-offset+128*1024*1024:
            raise ValueError('模型目录磁盘空间不足')
        download(sources(entry), final, entry['bytes'], entry['sha256'],
                 progress=progress, cancel_event=cancel_event, label='模型')
        if cancel_event is not None and cancel_event.is_set(): raise InterruptedError('下载已暂停')
        if not verify_file(final,entry): raise ValueError('模型下载校验失败，未启用该文件')
        _write_model_setting(mode,final,entry["sha256"])
    return dict(mode=mode,path=str(final),status='installed')


def file_digest(path):
    digest=hashlib.sha256()
    with path.open('rb') as source:
        while chunk:=source.read(8*1024*1024): digest.update(chunk)
    return digest.hexdigest()


def verify_file(path,entry):
    return path.stat().st_size==entry['bytes'] and file_digest(path)==entry['sha256']

