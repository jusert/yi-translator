# 一键启动与发行构建

## 两种「打包」与完整流程

「打包整个程序」有两种含义，对应两个独立产物：

| 目标 | 命令 | 产物 |
|---|---|---|
| 打包**整个程序源码**，可搬到另一台机器（含 Windows）继续构建 | `.venv/bin/python packaging/source_bundle.py` | `dist/Yi-build-source-0.2.0.zip`（`Yi-source/`，约 70 个文件） |
| 打包成**可直接运行的发行程序** | `packaging/prepare.py` → `packaging/build.py` → `packaging/smoke.py` | `dist/Yi/` 目录、`dist/Yi-linux-x64-0.2.0.tar.gz` 或 `dist/installer/Yi-Setup-0.2.0-windows-x64.exe` |

完整链路：锁依赖 → 准备资源（引擎/OCR/模型）→ 源码回归 → PyInstaller onedir 冻结 → 拷贝资源、文档、许可证 → 打归档/安装器 → 冻结程序自检 → 生成校验和。源码包只包含可复现构建的源码与脚本，**不含** `data/`、模型权重、`.venv`、`build-assets/`、`dist/`；换机构建时需要重新执行 `prepare.py` 下载并校验资源。运行期若缺少 `llama-server` 或模型，程序会按 `packaging/engines.lock.json`/`catalog.json` 自动下载校验到数据目录（详见 README「运行时与模型下载」，含国内镜像与 `YI_ENGINE_MIRRORS`/`YI_MODEL_MIRROR`）。

PyInstaller 不跨平台：Windows 安装程序必须在 Windows x64 + Python 3.12 + Inno Setup 6.5+ 上生成，Linux 只能产出 Linux 目录包与 tar.gz。`.github/workflows/build.yml` 的 `workflow_dispatch`（可选 `offline`、`cuda`）会在 `windows-latest` 与 `ubuntu-24.04` 上执行同一条链路并上传 artifact；工作流文件已就绪，不等于已提交仓库或跑过远端 CI。

## 一键脚本（Windows / Linux）

脚本布局：所有脚本都在 `scripts/` 目录（`package.sh/.bat`、`start.sh/.bat`、`yi`、`download_model.sh`），请从项目根目录按 `scripts/...` 路径调用。业务 `.py` 已归入 `yi/` 包（`infra/`、`domain/`、`application/` 三层，`main.py` 为统一入口），`core/` 为独立调度内核；源码包会包含这两棵目录树。

`scripts/package.sh`（Linux）与 `scripts\package.bat`（Windows）是统一入口，内部调用 `packaging/oneclick.py`，自动识别平台：

| 命令 | 作用 |
|---|---|
| `./scripts/package.sh` / `scripts\package.bat`（不带参数） | 一键打包并运行（等价 `all`） |
| `./scripts/package.sh build` | 一键打包：回归测试 → `prepare.py --ocr` → `build.py` → 冻结自检与 smoke → 源码包 → `SHA256SUMS.txt` |
| `./scripts/package.sh run` | 运行 `dist/Yi` 中已打包的程序（Linux 默认浏览器模式；Windows 默认 `YiLauncher.exe`） |
| `scripts\package.bat installer`（仅 Windows） | 用现有 `dist/Yi` 只生成安装程序，不重新打包；适合构建时未装 Inno Setup 的情况 |
| `./scripts/package.sh clean` | 清除 `dist/`、`build/`、`build-assets/`、`.ruff_cache/` 与 `__pycache__` |

`build` 选项：`--offline`（离线版，含标准模型，约 1.9GB 下载）、`--cuda`、`--no-webview`、`--no-installer`、`--iscc <路径>`（后四项 Windows 生效；`--cuda` 仅打包引擎文件，构建机无需 GPU，找不到 Inno Setup 时自动跳过安装程序）、`--skip-tests`、`--skip-verify`、`--no-source`。

`run` 选项：`--browser`、`--headless`、`--smoke-gui`，`--` 之后的参数透传给 `yi desktop`。

`installer` 选项：`--iscc <路径>`。ISCC.exe 自动查找顺序为 PATH → 注册表（Inno Setup 6 卸载项，含 32/64 位视图）→ `Program Files (x86)` / `Program Files` / `%LOCALAPPDATA%` 下的 `Inno Setup 6`；仍找不到时用 `--iscc` 显式指定。若报"ISCC.exe 无法识别"，多半是路径书写问题：Inno Setup 6 常装在 64 位目录 `C:\Program Files\Inno Setup 6\ISCC.exe`（不是 `(x86)`）；可在 PowerShell 用 `Get-ChildItem 'C:\Program Files','C:\Program Files (x86)' -Recurse -Filter ISCC.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName` 定位。注意 `yi.iss` 用的是相对路径，需在**项目根目录**执行，不要在 `dist` 目录里执行。安装器若提示 WebView2 已安装属正常，表示系统已有该运行库，不影响使用。

`clean` 选项：`--keep-assets`（保留 `build-assets` 下载缓存，避免重新下载引擎/OCR/模型）、`--venv`（同时删 `.venv`）、`--data`（同时删项目内 `data/` 用户数据，谨慎）、`--dry-run`（只列出将删路径）。默认保留源码、`docs/`、`samples/`、`presets/`、`tests/`、`data/` 与 `.venv`。

`scripts/package.sh` 优先使用 `.venv/bin/python`，没有时依次尝试 `python3.12`、`python3`；`scripts\package.bat` 依次尝试 `.venv\Scripts\python.exe`、`py -3.12`、`py -3`、`python`。首次 `build`/`all` 若没有 `.venv`，会自动创建并安装 `packaging/requirements.lock.txt`（需要网络；要求 Python 3.12+）。**已有的 `.venv` 也会在每次 `build`/`all` 时用同一锁文件执行 `pip install` 幂等补齐**：从旧机器复制或首次安装中断留下的 `.venv` 常缺 `httpx`、`pymupdf` 等包，会导致回归测试大面积 `ModuleNotFoundError`，这一步会自动修复。要彻底重建环境可用 `clean --venv` 后再 `build`。`run`/`clean` 也通过同一脚本执行，但只用标准库。

注意：在 Linux 上构建时项目路径不能含空格（PyInstaller 限制），例如 `doc-translator-gpt (Copy)` 这类目录请先改名为 `doc-translator-gpt-copy` 再执行 `build`；`run`/`clean` 不受影响，含空格的路径会给出明确提示而不是进入 PyInstaller。

## 用户体验

Windows：一个安装程序安装“译阅”，创建桌面/开始菜单快捷方式。双击打开独立桌面窗口；服务和模型进程在后台管理，用户不需要 Python、命令行或手动配置端口。关闭窗口进入托盘，托盘“退出译阅”保存任务并关闭所有受管理进程。重复启动激活已有窗口。

应用由 PyInstaller onedir 打包，再由 Inno Setup 封装安装程序。用户数据与模型配置保存在 `%LOCALAPPDATA%\Yi`，程序位于 `%LOCALAPPDATA%\Programs\Yi`；升级/卸载保留用户数据。模型可以独立下载和引用已有文件。

标准离线版包含 OCR 模型和标准翻译权重；GPU 版增加 CUDA 引擎及配套运行库。模型/引擎下载经清单校验，版本和依赖固定。下载使用 `.part` 断点文件，校验完成后才启用。

WebView2 离线安装程序由构建准备阶段取得，安装应用时自动执行。NVIDIA 驱动仍由目标系统提供；CUDA 引擎启动失败时，自动模式尝试随包 CPU 引擎，界面应以实际 offload 状态显示设备。

## Windows 构建

必须使用 Windows x64 构建环境、Python 3.12、Inno Setup 6.5+。PyInstaller 不跨操作系统生成原生包。

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install --require-hashes -r packaging\requirements.lock.txt
.venv\Scripts\python -B -m unittest discover -s tests -v
.venv\Scripts\python packaging\prepare.py --ocr --cuda --model --webview
.venv\Scripts\python packaging\build.py --offline --installer
```

输出：

```text
dist/Yi/YiLauncher.exe                        桌面入口
dist/Yi/yi.exe                                命令行/服务入口
dist/installer/Yi-Setup-0.2.0-windows-x64.exe    安装程序
```

`prepare.py --model` 下载约 1.91GB 标准权重，`--cuda` 下载 CUDA 引擎/库（约 780MB 的两个压缩包），`--webview` 下载离线 WebView2 安装程序，首次构建需要网络与足够磁盘空间。省略 `--model` 且不传 `--offline` 可以生成首次运行再准备模型的轻量版。可将已校验资源留在 `build-assets` 复用；`build.py --offline` 会再次核对权重 SHA256，不匹配就拒绝构建。`--iscc <路径>` 可指定 ISCC.exe，否则自动查找 `ISCC.exe` 或 `C:\Program Files (x86)\Inno Setup 6\ISCC.exe`。

**国内网络下载失败的处理（引擎/模型）：** `prepare.py` 准备引擎时会先复用本机已安装的那份（`data/runtimes/llama-cpu`、`runtimes/llama-cpu` 等目录里的 `llama-server.exe`，即程序之前自动下载好的），有就直接复制进 `build-assets`，**完全不联网**——所以"本地能运行"的机器通常无需重新下载引擎。需要下载时按 `YI_ENGINE_MIRRORS`（逗号分隔的 URL 前缀）→ 内置 GitHub 代理 → GitHub 原站的顺序尝试，支持 `.part` 断点续传与 SHA256 校验；设 `YI_ENGINE_MIRRORS=direct` 可只用原站。模型权重沿用 `YI_MODEL_MIRROR`（默认 ModelScope → hf-mirror → HuggingFace）。许可证与 WebView2 这类辅助资源下载失败只告警不中断构建。若代理都不可用，可自行用代理/环境变量把压缩文件放到 `build-assets/downloads/<文件名>`（`prepare.py` 会校验 SHA256 后直接采用）。

从源码包出发的等价操作：在 Windows 上解压 `Yi-build-source-0.2.0.zip`，进入 `Yi-source`，再执行上面第 1 步起的命令；包内 `config.json` 已由 `presets/defaults.json` 填充，不含构建机绝对路径。

### 构建机没有 NVIDIA GPU 也能构建

可以。整条构建链只做文件下载/解压、SHA256 校验、PyInstaller 打包和 Inno Setup 封装，**不执行任何 CUDA 程序**，也不需要构建机有 NVIDIA 显卡或驱动：

- `--cuda` 只是把 `engines.lock.json` 里两个约 780MB 的压缩包解压进 `build-assets/runtimes/llama-cuda`；不传 `--cuda` 时 `prepare.py` 跳过它。
- `build.py` 在 Windows 只强制检查 CPU 引擎 `build-assets/runtimes/llama-cpu/llama-server.exe` 存在，CUDA 不是必需项。
- OCR 用的 onnxruntime 是 CPU 版（仅 `CPUExecutionProvider`），与 GPU 无关；回归测试、`self-test` 与 `smoke.py` 都用模拟翻译后端，在无 GPU 的 Windows runner 上可全部跑完。

两种产物选择：

| 场景 | 准备命令 | 构建命令 |
|---|---|---|
| 纯 CPU 版（体积小约 780MB、下载更少） | `prepare.py --ocr --model --webview` | `build.py --offline --installer` |
| 通用版（有 GPU 用 CUDA，无 GPU 自动 CPU） | `prepare.py --ocr --cuda --model --webview` | `build.py --offline --installer` |

运行时的行为（`presets/defaults.json` 默认 `engine: auto`、`device: auto`）：`paths.engine_binary()` 用 `nvidia-smi -L` 探测；探测不到或 `runtimes/llama-cuda` 未打包时回退 `runtimes/llama-cpu`，`llm.desired_mode()` 随之把引擎模式定为 `cpu`（`-ngl 0`）。带 `--cuda` 但目标机没有可用 GPU 驱动时，`auto` 模式下 CUDA 启动失败会自动改用随包 CPU 引擎并输出日志。不要把 `engine` 显式改成 `llama-cuda` 再发给无 GPU 机器，否则会去找不存在的 CUDA 可执行文件并报「找不到 llama-server」。

注意复用 `build-assets` 时：如果之前跑过 `--cuda`，想把新包做成纯 CPU 版，需要先删掉 `build-assets/runtimes/llama-cuda`，否则它会被 `build.py` 一并拷进 `dist/Yi/runtimes`。

通过 `.github/workflows/build.yml` 的 workflow_dispatch 可构建 Windows 与 Linux；工作流包含源代码回归、冻结程序 PDF/OCR/CLI/宿主自检，以及 Windows 原生窗口加载自检。该文件已准备，不代表已经提交仓库或执行了远端 CI。

## Linux 构建和本地发行验证

```bash
.venv/bin/python -m pip install --require-hashes -r packaging/requirements.lock.txt
.venv/bin/python packaging/prepare.py --ocr
.venv/bin/python packaging/build.py
DOC_TRANSLATOR_DATA_DIR=/tmp/yi-frozen-check dist/Yi/yi self-test \
  --pdf samples/sample-paper.pdf --scan samples/sample-scan.pdf --out /tmp/yi-pages
.venv/bin/python packaging/smoke.py --exe dist/Yi/yi --pdf samples/sample-paper.pdf
```

生成 `dist/Yi-linux-x64-0.2.0.tar.gz`（`build.py` 在非 Windows 平台自动调用 `shutil.make_archive`，保留符号链接）。浏览器模式 `./yi desktop --browser` 自动管理本地服务；原生 pywebview 窗口还需要系统 GUI 组件，未包含在当前 Linux 目录包中。

若要做**离线版**，把第 2 步换成 `prepare.py --ocr --model`，第 3 步换成 `build.py --offline`；`dist/Yi/models` 会带上标准权重，`release.json` 的 `offline` 与 `models_bundled` 为 true。

### 源码包与校验和（收尾）

```bash
.venv/bin/python packaging/source_bundle.py     # 生成 dist/Yi-build-source-0.2.0.zip
cd dist
sha256sum Yi-linux-x64-0.2.0.tar.gz Yi-build-source-0.2.0.zip > SHA256SUMS.txt
sha256sum -c SHA256SUMS.txt
```

源码包内以 `Yi-source/` 为根，包含 `yi/`、`core/`、`static/`、`packaging/`、`presets/`、`docs/`、`tests/`、`samples/`、`.github/`、`scripts/` 与依赖锁文件；`config.json` 用 `presets/defaults.json` 覆盖，避免把开发机路径带进发行配置。解包后按上文「Windows 构建」或「Linux 构建」的命令继续即可。

## 进程和更新

- 冻结入口 `yi/main.py` 在任何业务导入前调用 `multiprocessing.freeze_support()`。
- 后端通过 `yi.exe serve` 启动，不能假设冻结程序旁存在 Python 命令。
- Windows Job Object 管理所拥有的后端/模型/解析进程；Linux 退出路径按所拥有的子进程树清理。
- 原生模型进程启动时隔离冻结 Python 的动态库搜索设置。
- 同一用户数据目录只允许一个服务实例；动态端口通过受限状态文件向 CLI 发现。
- 停止控制使用每次启动生成的本地令牌；端口冲突不扫描终止无关进程。
- 安装升级/卸载前调用已有版本 `yi.exe stop`，等待保存与退出后再替换应用文件。

## Windows 原生验收

在无 Python/开发工具的干净机器验证：安装、首次启动、离线 OCR、标准模型真实翻译、实际 GPU/CPU 状态、中文路径、导出保存、关闭到托盘、重复启动、升级、卸载保留数据。自动 GUI smoke 只能证明创建窗口并加载页面，不能替代完整人工交互验收。

当前开发主机为 Linux，本地无法完成 Windows 安装器执行和 WebView2/托盘交互验收。Windows 安装程序尚需在上述 Windows 构建环境生成并验收，不能将当前 Linux 产物视为 Windows 成品。

## 上游资料

- https://pyinstaller.org/en/stable/operating-mode.html
- https://pyinstaller.org/en/stable/common-issues-and-pitfalls.html
- https://pywebview.flowrl.com/guide/freezing.html
- https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/distribution
- https://github.com/ggml-org/llama.cpp/releases/tag/b13368
