"""One-click build / run / clean for Yi on Windows and Linux.

Run through scripts/package.sh (Linux) or scripts/package.bat (Windows), or directly:
    .venv/bin/python packaging/oneclick.py [build|run|clean|all]

Default (no subcommand) is `all`: build then launch the packaged program.
"""
from __future__ import annotations
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
WIN = sys.platform == 'win32'
LINUX = sys.platform.startswith('linux')


def log(message: str) -> None:
    print(f'[package] {message}', flush=True)


def _venv_python() -> Path:
    return ROOT / '.venv' / ('Scripts/python.exe' if WIN else 'bin/python')


def _in_project_venv() -> bool:
    return Path(sys.prefix).resolve() == (ROOT / '.venv').resolve()


def _sync_locked_deps(python: Path | None = None) -> None:
    """Re-apply the locked requirements so an old/incomplete .venv gets repaired.

    A .venv copied from another machine (or left over from a failed first run)
    often exists but is missing packages such as httpx / pymupdf.  pip is
    idempotent: re-running the locked install only downloads what is missing.
    """
    exe = str(python) if python is not None else sys.executable
    cmd = [exe, '-m', 'pip', 'install', '--disable-pip-version-check',
           '--require-hashes', '-r', str(ROOT / 'packaging/requirements.lock.txt')]
    result = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    if result.returncode:
        log('锁定依赖同步失败，pip 输出如下：')
        print((result.stdout + result.stderr)[-6000:])
        raise SystemExit(result.returncode)
    added = [line for line in result.stdout.splitlines()
             if line.startswith('Collecting ') or line.startswith('Installing ')]
    if added:
        log('已补齐缺失依赖：' + '、'.join(added[:8]))


def ensure_venv() -> None:
    """Run the build inside the project's locked virtual environment."""
    if sys.version_info < (3, 12):
        raise SystemExit(f'需要 Python 3.12+（当前 {sys.version.split()[0]}）')
    target = _venv_python()
    if _in_project_venv():
        # Already launched through .venv by scripts/package.bat|sh.  Still sync
        # the lock file: an inherited .venv may exist yet lack key packages.
        _sync_locked_deps()
        return
    if not target.is_file():
        log('首次使用：创建 .venv 并安装锁定依赖（需要网络）…')
        subprocess.run([sys.executable, '-m', 'venv', str(ROOT / '.venv')], cwd=str(ROOT), check=True)
        _sync_locked_deps(target)
    else:
        log('复用已有 .venv，先校验并补齐锁定依赖…')
        _sync_locked_deps(target)
    code = subprocess.call([str(target), str(Path(__file__).resolve()), *sys.argv[1:]], cwd=str(ROOT))
    raise SystemExit(code)


def run_cmd(cmd, *, env=None) -> int:
    log('$ ' + ' '.join(str(x) for x in cmd))
    return subprocess.run([str(x) for x in cmd], cwd=str(ROOT), env=env).returncode


def _temp_env(prefix: str) -> tuple[Path, dict]:
    folder = Path(tempfile.mkdtemp(prefix=prefix))
    env = dict(os.environ, DOC_TRANSLATOR_DATA_DIR=str(folder / 'data'))
    return folder, env


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        while chunk := handle.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------- build steps

def run_tests() -> None:
    folder, env = _temp_env('yi-regression-')
    try:
        code = run_cmd([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-v'], env=env)
        if code:
            raise SystemExit('回归测试失败')
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def prepare_assets(offline: bool, cuda: bool, webview: bool) -> None:
    cmd = [sys.executable, 'packaging/prepare.py', '--ocr']
    if offline:
        cmd.append('--model')
    if WIN:
        if webview:
            cmd.append('--webview')
        if cuda:
            cmd.append('--cuda')
    elif cuda or webview:
        log('提示：--cuda/--webview 仅在 Windows 构建时生效，已忽略')
    if run_cmd(cmd):
        raise SystemExit('资源准备失败')


def find_iscc(explicit: str | None) -> str | None:
    if explicit:
        if Path(explicit).is_file():
            return explicit
        raise SystemExit(f'找不到 ISCC.exe：{explicit}')
    found = shutil.which('ISCC.exe') or shutil.which('ISCC')
    if found:
        return found
    if not WIN:
        return None
    candidates: list[Path] = []
    # Registry is the most reliable: Inno Setup may install to 32-bit or 64-bit
    # Program Files, or a user-chosen directory.  Read both views + current user.
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for flag in ('KEY_READ', 'KEY_READ | KEY_WOW64_32KEY'):
                try:
                    key = winreg.OpenKey(hive, r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Inno Setup 6_is1',
                                         0, winreg.KEY_READ | (winreg.KEY_WOW64_32KEY if 'WOW64' in flag else 0))
                    with key:
                        location, _ = winreg.QueryValueEx(key, 'InstallLocation')
                    if location:
                        candidates.append(Path(location))
                    break
                except OSError:
                    pass
    except Exception:
        pass
    for base in (os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)'),
                 os.environ.get('ProgramFiles', r'C:\Program Files'),
                 os.environ.get('LOCALAPPDATA')):
        if base:
            candidates.append(Path(base) / 'Inno Setup 6')
    seen = set()
    for folder in candidates:
        for exe in ('ISCC.exe', 'ISCC64.exe'):
            path = folder / exe
            resolved = str(path).lower()
            if resolved not in seen:
                seen.add(resolved)
                if path.is_file():
                    return str(path)
    return None


def build_frozen(offline: bool, installer: bool, iscc: str | None) -> None:
    cmd = [sys.executable, 'packaging/build.py']
    if offline:
        cmd.append('--offline')
    if WIN and installer:
        found = find_iscc(iscc)
        if found:
            cmd += ['--installer', '--iscc', found]
        else:
            log('未找到 Inno Setup 6（ISCC.exe），跳过安装程序，仅生成 dist/Yi 目录。'
                '安装 Inno Setup 6 后可重跑，或加 --no-installer 显式跳过。')
    if run_cmd(cmd):
        raise SystemExit('PyInstaller 构建失败')


def do_installer(iscc: str | None) -> None:
    """Build only the Inno Setup installer from an existing dist/Yi directory.

    Use this after a successful build that skipped the installer (e.g. Inno
    Setup was not installed at the time), avoiding a full rebuild.
    """
    if not WIN:
        raise SystemExit('安装程序只能在 Windows 上生成')
    out = ROOT / 'dist/Yi'
    if not out.is_dir() or not (out / 'yi.exe').is_file():
        raise SystemExit('未找到 dist/Yi/yi.exe，请先完整构建：scripts/package.bat build')
    if not (out / 'prerequisites/MicrosoftEdgeWebView2RuntimeInstallerX64.exe').is_file():
        raise SystemExit('缺少 WebView2 离线安装器，请先构建：scripts/package.bat build --offline 或 prepare.py --webview')
    compiler = find_iscc(iscc)
    if not compiler:
        raise SystemExit('找不到 ISCC.exe。请安装 Inno Setup 6，或用 --iscc 指定完整路径，'
                         '例如：scripts/package.bat installer --iscc "D:\\Tools\\Inno Setup 6\\ISCC.exe"')
    log('使用 ISCC：' + compiler)
    if subprocess.run([compiler, str(ROOT / 'packaging/yi.iss')], cwd=str(ROOT)).returncode:
        raise SystemExit('安装程序生成失败')
    installer = ROOT / 'dist/installer/Yi-Setup-0.2.0-windows-x64.exe'
    if installer.is_file():
        log('安装程序已生成：' + str(installer))
        write_checksums()
        show_outputs()
    else:
        raise SystemExit('ISCC 执行成功但未找到预期安装器：' + str(installer))


def verify_frozen() -> None:
    exe = ROOT / 'dist/Yi' / ('yi.exe' if WIN else 'yi')
    if not exe.is_file():
        raise SystemExit(f'未找到冻结程序：{exe}')
    folder = Path(tempfile.mkdtemp(prefix='yi-frozen-'))
    try:
        env = dict(os.environ, DOC_TRANSLATOR_DATA_DIR=str(folder / 'data'), YI_WARM='0')
        if run_cmd([exe, 'self-test', '--pdf', 'samples/sample-paper.pdf',
                    '--scan', 'samples/sample-scan.pdf', '--out', folder / 'pages'], env=env):
            raise SystemExit('冻结程序自检失败')
        if run_cmd([sys.executable, 'packaging/smoke.py', '--exe', exe,
                    '--pdf', 'samples/sample-paper.pdf']):
            raise SystemExit('冻结程序冒烟测试失败')
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def build_source_bundle() -> None:
    if run_cmd([sys.executable, 'packaging/source_bundle.py']):
        raise SystemExit('源码包生成失败')


def write_checksums() -> None:
    dist = ROOT / 'dist'
    patterns = (['Yi-linux-x64-*.tar.gz', 'Yi-build-source-*.zip'] if LINUX
                else ['installer/Yi-Setup-*.exe', 'Yi-build-source-*.zip'])
    files: list[Path] = []
    for pattern in patterns:
        files.extend(sorted(dist.glob(pattern)))
    if not files:
        log('未找到可生成校验和的产物')
        return
    lines = [f'{sha256_file(path)}  {path.relative_to(dist).as_posix()}' for path in files]
    (dist / 'SHA256SUMS.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    log('校验和已写入 dist/SHA256SUMS.txt：')
    for line in lines:
        log('  ' + line)


def show_outputs() -> None:
    dist = ROOT / 'dist'
    log(f'构建完成，产物位于 {dist}：')
    if not dist.exists():
        return
    for path in sorted(dist.iterdir()):
        if path.is_file():
            log(f'  {path.relative_to(ROOT)}  ({path.stat().st_size / 1048576:.1f} MB)')
        else:
            log(f'  {path.relative_to(ROOT)}/  (目录)')


def do_build(args) -> None:
    if not WIN and any(ch.isspace() for ch in str(ROOT)):
        raise SystemExit(
            f'构建目录包含空格，PyInstaller 在 Linux 下无法打包：{ROOT}\n'
            '请先把目录改名（例如 doc-translator-gpt-copy）再运行。'
        )
    ensure_venv()
    mode = '离线版（随包标准模型）' if args.offline else '轻量版（首次运行再准备模型）'
    log(f'平台：{sys.platform}；打包模式：{mode}')
    if not args.skip_tests:
        run_tests()
    prepare_assets(offline=args.offline, cuda=args.cuda, webview=not args.no_webview)
    build_frozen(offline=args.offline, installer=not args.no_installer, iscc=args.iscc)
    if not args.skip_verify:
        verify_frozen()
    if not args.no_source:
        build_source_bundle()
    write_checksums()
    show_outputs()


# ------------------------------------------------------------------ run step

def do_run(*, browser: bool = False, headless: bool = False, smoke_gui: bool = False,
           passthrough: list[str] | None = None) -> None:
    dist = ROOT / 'dist/Yi'
    if not dist.is_dir():
        raise SystemExit('尚未构建：先运行 scripts/package.sh build（或 scripts/package.bat build）')
    yi = dist / ('yi.exe' if WIN else 'yi')
    launcher = dist / 'YiLauncher.exe'
    passthrough = list(passthrough or [])
    if browser or headless or smoke_gui or passthrough:
        cmd = [yi, 'desktop']
        if browser:
            cmd.append('--browser')
        if headless:
            cmd.append('--headless')
        if smoke_gui:
            cmd.append('--smoke-gui')
        cmd += passthrough
    elif WIN and launcher.is_file():
        cmd = [launcher]
    else:
        cmd = [yi, 'desktop'] + ([] if WIN else ['--browser'])
    log('启动：' + ' '.join(str(x) for x in cmd))
    raise SystemExit(subprocess.call([str(x) for x in cmd], cwd=str(dist)))


# ---------------------------------------------------------------- clean step

def _checked_target(path: Path) -> Path:
    root = ROOT.resolve()
    resolved = path.resolve()
    if resolved == root or root not in resolved.parents:
        raise SystemExit(f'拒绝删除项目外路径：{resolved}')
    return resolved


def do_clean(args) -> None:
    targets: list[Path] = [ROOT / 'dist', ROOT / 'build', ROOT / '.ruff_cache']
    if not args.keep_assets:
        targets.append(ROOT / 'build-assets')
    if args.venv:
        targets.append(ROOT / '.venv')
    if args.data:
        targets.append(ROOT / 'data')
    targets += sorted(p for p in ROOT.rglob('__pycache__')
                      if p.is_dir() and not any(part in ('.venv', '.git') for part in p.parts))
    removed = 0
    for target in targets:
        if not target.exists() and not target.is_symlink():
            continue
        resolved = _checked_target(target)
        relative = resolved.relative_to(ROOT.resolve())
        if args.dry_run:
            log(f'将删除 {relative}/' if resolved.is_dir() else f'将删除 {relative}')
            continue
        if resolved.is_dir() and not resolved.is_symlink():
            shutil.rmtree(resolved)
        else:
            resolved.unlink()
        removed += 1
        log(f'已删除 {relative}')
    if args.dry_run:
        log('（dry-run，未实际删除）')
    else:
        keep = '源码、docs、samples、presets、tests'
        keep += '、data' if not args.data else ''
        keep += '、build-assets' if args.keep_assets else ''
        keep += '、.venv' if not args.venv else ''
        log(f'清理完成，共删除 {removed} 项；保留 {keep}')


# ---------------------------------------------------------------------- cli

def _build_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument('--offline', action='store_true', help='离线版：打包标准翻译模型（下载约 1.9GB）')
    parent.add_argument('--cuda', action='store_true', help='Windows：打入 CUDA 引擎与运行库（约 780MB，构建机无需 GPU）')
    parent.add_argument('--no-webview', action='store_true', help='Windows：不下载离线 WebView2 安装器')
    parent.add_argument('--no-installer', action='store_true', help='Windows：跳过 Inno Setup 安装程序')
    parent.add_argument('--iscc', help='Windows：ISCC.exe 路径（默认自动查找 Inno Setup 6）')
    parent.add_argument('--skip-tests', action='store_true', help='跳过源码回归测试')
    parent.add_argument('--skip-verify', action='store_true', help='跳过冻结程序自检与冒烟测试')
    parent.add_argument('--no-source', action='store_true', help='不生成源码包')
    return parent


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog='package', description='译阅一键打包 / 运行 / 清理（Windows 与 Linux）')
    sub = parser.add_subparsers(dest='command')
    parent = _build_parent()
    sub.add_parser('build', parents=[parent], help='一键打包（回归 → 资源 → 冻结 → 自检 → 源码包 → 校验和）')
    sub.add_parser('all', parents=[parent], help='一键打包并运行（不带子命令时的默认行为）')
    run = sub.add_parser('run', help='运行已打包的程序')
    run.add_argument('--browser', action='store_true', help='用系统浏览器模式启动')
    run.add_argument('--headless', action='store_true', help='无窗口模式启动后台服务（测试用）')
    run.add_argument('--smoke-gui', action='store_true', help='原生窗口加载自检')
    run.add_argument('rest', nargs=argparse.REMAINDER, help='`--` 之后的参数透传给程序')
    clean = sub.add_parser('clean', help='清除打包产物与缓存')
    clean.add_argument('--keep-assets', action='store_true', help='保留 build-assets 下载缓存（避免重新下载引擎/OCR/模型）')
    clean.add_argument('--venv', action='store_true', help='同时删除 .venv（下次打包会重建）')
    clean.add_argument('--data', action='store_true', help='同时删除项目内 data/（用户任务数据，谨慎）')
    clean.add_argument('--dry-run', action='store_true', help='只列出将删除的路径')
    installer = sub.add_parser('installer', help='仅用现有 dist/Yi 生成 Windows 安装程序（无需重新打包）')
    installer.add_argument('--iscc', help='ISCC.exe 路径（默认自动查找 Inno Setup 6）')
    args = parser.parse_args()
    if args.command is None:
        args = parser.parse_args(['all'])
    return args


def main() -> int:
    args = parse_args()
    if args.command == 'clean':
        do_clean(args)
        return 0
    if args.command == 'run':
        rest = list(args.rest)
        if rest[:1] == ['--']:
            rest = rest[1:]
        do_run(browser=args.browser, headless=args.headless, smoke_gui=args.smoke_gui, passthrough=rest)
        return 0
    if args.command == 'installer':
        do_installer(args.iscc)
        return 0
    if args.command in ('build', 'all'):
        if not (WIN or LINUX):
            raise SystemExit('仅支持 Windows 与 Linux')
        do_build(args)
        if args.command == 'all':
            do_run()
        return 0
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
