<div align="center">
  <img src="static/brand/yi-mark.svg" width="52" height="52" alt="译阅 Yi Translator">
  <h1>译阅 · Yi Translator</h1>
  <p>快速、方便、较高性能的纯本地离线 PDF 文献阅读与流式翻译工具</p>
  <p>
    <a href="https://github.com/jusert/yi-translator/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="License: MIT"></a>
    <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.12-3776AB.svg" alt="Python 3.12"></a>
    <a href="https://github.com/ggml-org/llama.cpp"><img src="https://img.shields.io/badge/llama.cpp-Local%20GGUF-19C76B.svg" alt="llama.cpp"></a>
    <a href="#核心理念"><img src="https://img.shields.io/badge/PDF%20%2B%20OCR-Offline-244B35.svg" alt="PDF + OCR"></a>
  </p>
</div>

---

## 实机演示

![译阅实机演示](docs/media/demo.gif)

[观看高清演示视频 (MP4)](docs/media/demo.mp4)

> 本地 `Hy-MT3 1.8B`（GPU）翻译 `samples/sample-paper.pdf`（2 页 16 段约 2.5s），包含上传解析、流式双语对照与深浅主题切换

---

## 核心理念

围绕一个简单目标设计：**在自己的电脑上，也能拥有快速、方便、较高性能的本地文档翻译体验**

- **本地离线运行**：基于 `llama.cpp` 运行本地 GGUF 模型（默认标准档 `Hy-MT3 1.8B`，可选高质量档 `Hy-MT3 7B`），无需云端 API
- **开箱即用**：自动探测 NVIDIA CUDA / CPU，首次使用页支持下载或导入已有模型与推理引擎；下载内置 ModelScope → hf-mirror → HuggingFace 多镜像回退、断点续传与 SHA256 校验
- **较高性能的本地调度**：
  - 多文档并发 + 单文档多路流式并发，推理槽位与请求上限独立可控
  - 在飞相同翻译请求自动去重并共享一次推理，减少重复计算
  - PDF 独立 `spawn` 进程解析并按内容指纹缓存；SQLite WAL 持久化译文缓存（历史实测命中约 `0.197 ms/次`）
  - 表格支持单元格级缓存与完成检查点，失败重试保留已成功单元格；可选边解析边翻译
- **双语对照阅读**：左右分栏原页与译文对照、点击双向联动高亮、对齐原文排版 / 流式阅读切换、扫描件自动 OCR、术语表强制替换、离线双语 ZIP 归档

---

## 快速开始

### 源码运行

建议 Python **3.12**，项目不包含写死的本机路径，克隆或移动目录后均可直接运行：

```bash
# 创建虚拟环境并安装依赖（仅 Web 模式可用 requirements.txt）
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-desktop.txt

# 复制本地配置模板（config.json 已被 .gitignore 忽略）
cp config.example.json config.json

# 启动浏览器版（默认 http://127.0.0.1:8000）
./scripts/start.sh

# 或使用统一入口管理服务 / 桌面窗口
./scripts/yi desktop --browser    # 自动管理服务并打开系统浏览器
./scripts/yi desktop              # 原生窗口（Linux 需系统 GUI / WebKitGTK 依赖）
./scripts/yi stop
```

Windows 开发环境可使用 `.venv\Scripts\python yi\main.py desktop` 或 `scripts\start.bat`

### 模型准备与常用 CLI

首次访问 `/setup`（或侧栏底部「模型与设置」）可在线准备模型或导入本机 GGUF，也可以直接使用 CLI：

```bash
./scripts/yi model install fast
./scripts/yi model install quality
./scripts/yi model import ./models/translation/hy-mt3-1.8b/Hy-MT3-1.8B-Q8_0.gguf
./scripts/yi status --json
./scripts/yi upload paper.pdf --model fast --wait
```

首页「上传后自动开始翻译」默认关闭，保留先解析确认模型再翻译的流程；开启后，已解析块会立即进入翻译队列

### 桌面发行与一键打包

```bash
./scripts/package.sh              # Linux：打包并运行（Windows 用 scripts\package.bat）
./scripts/package.sh build        # 仅打包：回归 → 资源 → 冻结 → 自检 → 源码包 → 校验和
./scripts/package.sh run          # 运行 dist/Yi 中的独立可执行程序
./scripts/package.sh clean        # 清理 dist/build/build-assets/缓存
```

Windows 发行目标为 `Yi-Setup-0.2.0-windows-x64.exe`（关闭窗口保留托盘后台任务，通过托盘退出并保存进度）。Windows 安装包必须在原生 Windows 构建（已提供 `.github/workflows/build.yml`），详情见 [docs/PACKAGING.md](docs/PACKAGING.md)

---

## 性能与调度表现

以下数据均来自仓库内可核查的实测与验证记录（详见 [benchmark/BENCHMARK.md](benchmark/BENCHMARK.md) 与 [docs/VALIDATION.md](docs/VALIDATION.md)）：

- **SQLite 译文缓存命中**：约 `0.197 ms/次`（相对 CPU 未命中中块 `1409 ms`，大幅降低重复阅读与重试开销）
- **并发槽位调度（CPU `-np 2`）**：2 路并发中块相对串行加速 `1.68×`；增大到 `-np 4` 后 8 块并发吞吐相对 `-np 2` 提升 `1.73×`
- **同请求共享去重**：`benchmark/runtime.json`（模拟 2 槽位、32 请求 4 类重复文本）将后端调用从 32 次降为 4 次；真实模型短句验证（`benchmark/live_cpu.json`、`benchmark/live_gpu.json`）均将 4 个相同请求合并为 1 次推理，GPU 日志确认 `Hy-MT3-1.8B-Q8_0` 完整卸载 `33/33 layers to GPU`
- **解析与翻译分层**：普通文字 PDF 渲染稳定约 `42 ms/页`，OCR 页耗时远高于文本页，独立进程解析配合内容指纹缓存避免阻塞事件循环

> 注：模拟调度结果仅验证去重与并发控制，不等同于真实 GPU 的通用 tokens/s 加速比

---

## 配置与数据

配置优先级：`环境变量` > `用户目录 config.json` > `源码目录 config.json` > `presets/defaults.json`（冻结发行不读取源码目录的 `config.json`）

- 本机可复制 `config.example.json` 为 `config.json`；`model_dir` 与 `models.*` 均支持**相对于项目根目录的路径**或绝对路径
- 冻结版用户数据默认保存在 `%LOCALAPPDATA%\Yi`（Windows）或 `$XDG_DATA_HOME/yi`（Linux）；在程序旁放置 `portable.flag` 可改用 `user-data/`

| 配置项 | 默认 | 含义 |
|---|---|---|
| `parallel` | `2` | 同时执行的文档数 |
| `in_job` | `2` | 单篇文档的并发翻译消费者数 |
| `server_slots` | `2` | `llama-server` 推理槽位数 |
| `max_inflight_requests` | `2` | 共享模型 runtime 的实际在飞请求上限 |
| `parse_workers` | `1` | PDF 独立解析进程数 |
| `engine` | `auto` | `auto` / `llama-cpu` / `llama-cuda` |
| `model_dir` | 数据目录 `models/` | 模型存储根目录 |

常用环境变量：`DOC_TRANSLATOR_DATA_DIR`、`YI_MODEL_DIR`、`YI_MODEL_MIRROR`（`modelscope` / `hf-mirror` / `huggingface` / `auto`）、`YI_ENGINE_MIRRORS`、`LLAMA_BIN`、`LLAMA_URL`、`YI_WARM=0`

---

## 自定义模型与热插拔（兼容任意 GGUF）

默认内置并推荐两档本地翻译模型：**`fast`（Hy-MT3 1.8B，速度快、显存占用低）** 与 **`quality`（Hy-MT3 7B，译文质量更高）**。由于底层通过 `llama-server` 的 OpenAI 兼容 `/v1/chat/completions` 接口推理，**任意兼容 `llama.cpp`、带 Chat Template 且能遵循翻译指令的 GGUF 对话模型**均可热插拔接入：

- **方式一：直接放入 `models/` 目录（热插拔）**  
  将新的 `.gguf` 文件放入 `models/`（或 `model_dir` 指定的目录），点击首页「刷新模型」、`/setup` 页「重新扫描」，或运行：
  ```bash
  ./scripts/yi model reload
  ```
  服务会即时重新扫描并出现在模型下拉框中，无需修改代码或重启 Web 服务（实际切换模型时会在空闲状态自动重启 `llama-server` 加载新权重）

- **方式二：在 `config.json` 中显式注册或通过 CLI 导入**  
  ```json
  {
    "model_dir": "models",
    "models": {
      "fast": "translation/hy-mt3-1.8b/Hy-MT3-1.8B-Q8_0.gguf",
      "quality": "translation/hy-mt3-7b/Hy-MT3-7B-Q4_K_M.gguf",
      "qwen-custom": {
        "path": "custom/Qwen2.5-7B-Instruct-Q4_K_M.gguf",
        "label": "自定义 · Qwen2.5 7B",
        "max_ctx": 8192,
        "strip_think": true
      }
    }
  }
  ```
  也可用 CLI 直接注册自定义模型 ID：
  ```bash
  ./scripts/yi model import ./models/custom/my-model.gguf --mode my-model
  ```

- **思考型模型输出过滤**：默认开启 `strip_think: true`，会在流式输出阶段自动剥离前导 `<think>...</think>` 与 `<thought>...</thought>` 推理片段，方便接入 Qwen3、DeepSeek-R1-Distill 等通用或推理模型

> [!NOTE]
> **第三方模型下载与版权说明**：本仓库仅提供工具源码，**不包含、不分发任何模型权重**。除默认 `Hy-MT3 1.8B` / `Hy-MT3 7B` 外，你也可以自行从 ModelScope、HuggingFace 等官方或开源社区渠道下载其他兼容 `llama.cpp` 的 GGUF 模型（如 Qwen2.5 / Qwen3、Gemma、Llama-3、Mistral 等）在本地使用，并请遵守对应模型的开源许可协议与使用条款

---

## 界面与设计系统（Summit / p-ui）

Web 阅读器（`static/index.html`）、模型准备页（`static/setup.html`）与离线双语归档导出样式（`yi/application/archive.py`）基于自研设计系统 **Summit（`summit-design-system@0.2.1`）** 的原生 CSS 主题：

- 应用本身使用原创双页对照标识 [yi-mark.svg](static/brand/yi-mark.svg) 与 [favicon.svg](static/brand/favicon.svg)
- 默认森林深色主题（Forest），侧栏底部与 `/setup` 支持切换浅色主题（Light，偏好保存于 `localStorage.yi_theme`）
- 主题可分发资源位于 `static/summit/`，许可说明见 [FONT-NOTICES.md](static/summit/licenses/FONT-NOTICES.md)

```bash
npm run ui:sync                                # 优先使用 npm 包，否则读取 ../p-ui
node scripts/sync-p-ui.mjs --from ../p-ui      # 显式从本地 p-ui 源码只读导出
```

---

## 架构与目录结构

依赖方向：`yi/infra` → `yi/domain` → `core` → `yi/application` → `yi/main.py`（详见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)）

| 目录 / 文件 | 用途 |
|---|---|
| `yi/` | 业务主包（`infra/`、`domain/`、`application/`、`main.py`） |
| `core/` | 可独立复用的文档解析、Pipeline 与翻译调度内核（延迟导入） |
| `static/` | Web 阅读器、设置页、原创 `brand/` 标识与 `summit/` 主题资源 |
| `scripts/` | 启动、CLI、打包、模型下载与 `sync-p-ui.mjs` 同步脚本 |
| `presets/` | 默认配置 `defaults.json` |
| `config.example.json` | 本地 `config.json` 配置模板 |
| `packaging/` | 跨平台打包配置、依赖锁定与下载清单 |
| `tests/` | 单元与集成测试（默认使用模拟模型） |
| `benchmark/` | 解析、翻译、调度与真实模型基准脚本及历史数据 |
| `samples/` | 自检与测试用示例 PDF |
| `docs/` | 架构、打包、验证文档与 `media/` 演示素材 |

---

## 开发与测试

```bash
# 单元与集成测试（默认使用模拟模型，不修改现有任务与缓存）
DOC_TRANSLATOR_DATA_DIR=/tmp/yi-tests .venv/bin/python -B -m unittest discover -s tests -v

# 调度模拟基准与 PDF / OCR 自检
.venv/bin/python -B benchmark/runtime.py
DOC_TRANSLATOR_DATA_DIR=/tmp/yi-selftest .venv/bin/python -B yi/main.py self-test \
  --pdf samples/sample-paper.pdf --scan samples/sample-scan.pdf --out /tmp/yi-pages

# 显式真实模型短句验证
.venv/bin/python -B benchmark/live.py --model <path-to-gguf> --engine <llama-server> --out /tmp/yi-live
```

---

## 当前边界

- Windows 安装程序执行、原生 WebView2 窗口与托盘交互需在原生 Windows 环境完成构建与验收（Linux 已验证冻结程序、PDF/OCR 与服务/CLI 链路）
- 历史大量任务仍会在启动时完整加载；短段批量合并翻译尚未启用（避免破坏版面回填与语义对应）
- 更多技术细节见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)、[docs/PACKAGING.md](docs/PACKAGING.md)、[docs/VALIDATION.md](docs/VALIDATION.md)

---

## 开源协议

本项目基于 **[MIT License](LICENSE)** 开源。随附字体 `JetBrainsMono-BoldItalic.ttf` 遵循 SIL Open Font License 1.1，原文见 [static/summit/licenses/JetBrainsMono-OFL.txt](static/summit/licenses/JetBrainsMono-OFL.txt)
