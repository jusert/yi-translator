"""Resumable, checksum-verified downloads with fallback between mirror sources."""
from __future__ import annotations
import hashlib
from pathlib import Path
import urllib.request


def digest_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as source:
        while chunk := source.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def download(candidates, final, total: int, sha256: str, *, progress=None, cancel_event=None, label='下载'):
    """Try mirror sources in order; resume from ``.part``; verify size and SHA256 before committing."""
    if not candidates:
        raise ValueError('没有可用的下载源')
    final = Path(final)
    part = final.with_suffix(final.suffix + '.part')
    errors: list[str] = []
    for name, url in candidates:
        try:
            offset = part.stat().st_size if part.exists() else 0
            if offset > total:
                part.unlink()
                offset = 0
            if offset < total:
                print(f'[{label}] 从 {name} 下载 {final.name}（{offset / 1048576:.0f} / {total / 1048576:.0f} MB）', flush=True)
                headers = {'User-Agent': 'yi/0.2'}
                if offset:
                    headers['Range'] = f'bytes={offset}-'
                request = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(request, timeout=30) as response:
                    if offset and response.status != 206:
                        offset = 0
                    if response.status == 206 and not response.headers.get('Content-Range', '').startswith(f'bytes {offset}-'):
                        raise ValueError('服务器返回的续传范围不匹配')
                    with part.open('ab' if offset else 'wb') as out:
                        while chunk := response.read(1024 * 1024):
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError('下载已暂停，可再次操作继续')
                            offset += len(chunk)
                            if offset > total:
                                raise ValueError('下载超过预期大小')
                            out.write(chunk)
                            if progress:
                                progress(offset, total)
            if not part.exists() or part.stat().st_size != total:
                raise ValueError('文件大小不匹配')
            if sha256 and digest_file(part) != sha256:
                part.unlink(missing_ok=True)
                raise ValueError('校验失败，已删除损坏文件，请重试')
            part.replace(final)
            return final
        except InterruptedError:
            raise
        except Exception as error:
            errors.append(f'{name}: {error}')
    raise ValueError(f'{label}失败（已尝试 {"、".join(str(name) for name, _ in candidates)}）：' + '；'.join(errors[-3:]))

