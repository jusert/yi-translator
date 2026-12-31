# 验证记录

本次验证使用独立临时目录与随机本地端口，不修改既有任务和现有模型服务。当前主机为 Linux；所有 Windows 构建/GUI 支持代码仍需在原生 Windows 上验证。

最终回归：27 项通过。Ruff F821/F811/E9、Python 编译、JavaScript 语法与工作流 YAML 检查通过。

## 源代码功能验证

`python -B -m unittest discover -s tests -v` 覆盖：

- 请求全局限流、同请求共享、单订阅取消、最后订阅取消。
- 文本与二进制能力共享资源入口，注册延迟加载与实例复用。
- 表格失败后保留完成单元格，可选缓存故障不丢译文。
- Pipeline 异步来源、处理重叠、背压、关闭、满队列取消、异常传播、聚合排序与文档隔离。
- SQLite 持久化与重开、快照有序写入、跨进程锁。
- 真实 PDF 独立进程解析，模拟翻译、缓存复用、导出、重新加载任务。
- 上传自动流式翻译、内容解析缓存、SSE 重同步。
- 桌面宿主后台服务启动、激活、退出清理，中文模型路径导入。
- OpenAI 兼容后端的模型实例隔离、流式协议。
- 上下文不足边界、零 offload 的设备状态识别。
- 模型下载源顺序（ModelScope → hf-mirror → HuggingFace）与覆盖；断点续传、源回退、校验失败清理；引擎 zip/tar 包解压。
- 隔离数据目录模拟缺少运行时：自动下载并解压 Linux CPU 引擎（约 23MB），`llama-server --version` 正常，再次调用直接复用。

静态检查包括 Python 编译、JavaScript `node --check`、Ruff 未定义名称/语法检查。

## 冻结发行程序

Linux PyInstaller 目录程序已实际运行以下检查：

1. 文本 PDF：2 页，第一页产生 7 个块。
2. 扫描件：2 页，第一页产生 7 个块，OCR=true；使用随程序打包的本地 OCR 模型。
3. 冻结宿主启动冻结后端，CLI 上传 PDF，真实解析 16 个块，CLI 查询状态，停止后进程退出。

复现入口：`yi/main.py self-test` / `packaging/smoke.py`。这些检查使用模拟翻译，不加载真实 LLM。

## 调度模拟基准

`benchmark/runtime.json`：32 个请求包含 4 种重复文本，模拟推理引擎只有 2 个槽位。基线 32 次后端调用，共享 runtime 4 次后端调用。该结果验证减少重复推理，不能作为真实 GPU 加速比。

## 真实模型验证

`benchmark/live_cpu.json` 使用固定的 b13368 CPU 发行引擎；`benchmark/live_gpu.json` 使用本机 CUDA 构建。模型为已有 Hy-MT3-1.8B-Q8_0。

GPU 日志确认 `offloaded 33/33 layers to GPU`，CUDA 模型缓冲区约 1815 MiB，KV 缓冲区 256 MiB。

每次仅发送 4 个相同短句请求，结果合并为 1 次真实推理，返回正常中文译文；随后重复请求命中持久化缓存。记录包含实际设备状态与耗时，仅是短句功能/调度验证，不是长论文吞吐或 P95 性能报告。GPU 日志保存在 `benchmark/live_gpu.log` 供核查 offload。

## 尚未闭环

- Windows 安装器执行、WebView2 原生窗口、托盘、升级/卸载交互和 Windows GPU 推理。本次提供了构建工作流与 GUI smoke，尚未执行远端 CI。
- Linux 原生桌面窗口的 GUI 依赖与交互验收；本地验证的是独立程序和服务/CLI 链路。
- 完整论文、长时间负载、多用户公平性、不同 CPU/GPU 和显存压力测试。
- TTS/ASR/总结模型实际接入、多模型显存驻留/自动卸载。

`benchmark/live.py` 只有在显式提供模型和引擎路径时运行真实推理。常规回归与安装自检使用模拟后端。
