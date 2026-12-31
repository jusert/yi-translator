# 架构与性能优化

## 运行链路

```text
桌面宿主 / 浏览器 / CLI
        ↓
FastAPI + JobManager
        ├─ ParseRuntime：spawn 进程，进程内部打开和关闭 PDF
        ├─ Pipeline：异步来源 + 有界 Channel + 结构化取消
        ├─ TranslationScheduler：块/单元格缓存、重试与事件
        └─ KernelRuntime
                ├─ 文档并发闸门
                └─ ModelRuntime：请求槽位、预热、相同请求共享
                        └─ 后端实例
```

业务代码按 `yi/` 包分层：`yi/infra/` 提供路径、存储、下载与平台适配；`yi/domain/` 提供文档解析、模型/引擎管理与本地翻译；`yi/application/` 提供 FastAPI、任务状态机、CLI、桌面宿主与归档；`yi/main.py` 是源码与冻结程序共用的统一入口。`core/` 保持为可独立复用的文档解析与翻译调度内核，依赖方向为 `infra → domain → core → application → main`。

`core` 的公共导出改为延迟导入，单独使用 Pipeline 不导入 PDF、Web 或默认 LLM 模块。`EventSink` 统一为 `sink(type_, **payload)`。

## 已实现的性能与正确性改进

1. 请求上限包在模型后端入口，直接调用 `runtime.scheduler` 也受限；文档数与服务槽位可独立配置。
2. 相同模型、文本、语言、术语与上下文的在飞请求共享一次推理，各订阅者获得完整增量；单个订阅取消不影响其他订阅者，最后一个退出则取消底层请求。
3. SQLite 由专用线程持有连接，使用 WAL，异步缓存接口不阻塞事件循环；可选缓存写失败不会丢弃已经生成的译文。
4. 表格增加单元格缓存和带键的完成检查点，失败重试复用已成功单元格。整表缓存与单元格缓存带不同命名空间。
5. 上下文估算不足时明确请求重新切分，不再申请超过剩余估算的输出长度。当前仍为字符估算，尚未实现 tokenizer 级准确预检。
6. PDF 使用独立进程；取消等待原生工作结束后再删除任务文件。解析缓存使用文档内容指纹、解析版本及依赖版本，重复导入复用元数据与页面图。
7. Job 快照脱离可变状态后交给顺序写入线程；合并待写快照，失败重试并通过 `/api/meta.persistence_errors` 暴露。
8. Pipeline 接入 Web 执行链；可选择上传后直接开始翻译。默认仍先解析后确认。
9. Channel 关闭不占队列容量，多消费者可以正常排空；取消监视覆盖生产者/消费者等待队列的情况。
10. 聚合对同文档 Packet 按 seq 排序，拒绝混合文档，并限制收集条数。
11. 可靠扇出保留全局背压；可显式选择 best_effort 丢弃慢分支数据并计数。需要无损独立追赶的音频分支应消费持久化产物引用，不能用内存队列无限隔离。
12. 浏览器文本更新按帧合并，页面建立块索引，去掉重复总进度更新；SSE 无法回放时重新同步快照。
13. 导出使用一致快照、按任务序列版本缓存归档，并在 Web 层串行生成同任务同类型归档，避免共享临时文件与 Windows 打开文件替换问题。

## 能力扩展

`RuntimeRegistry` 注册 `RuntimeSpec` 和轻量后端工厂。注册时不加载依赖或权重；多个能力可以解析到同一个 runtime 实例。工厂应只创建连接/适配器，权重加载放在 `ensure_ready()`。

```python
from core import RuntimeRegistry, RuntimeSpec, OpenAIBackend
registry = RuntimeRegistry()
registry.register(
    RuntimeSpec('translator', ('translate',), 'my-model-v1', max_inflight=2),
    lambda: OpenAIBackend('http://127.0.0.1:8091', 'my-model-v1'),
)
runtime = registry.resolve('translate')
```

任意能力可通过 `async with runtime.request() as backend:` 持有完整推理/音频流的请求槽位。翻译在这个通用入口上额外提供文本请求共享。

新导入/下载的模型将权重 SHA256 写入配置，缓存键纳入该版本；已有未声明版本的源码配置继续兼容旧缓存。

OpenAI 兼容后端的服务地址、模型和 HTTP 客户端由实例持有，可接不同模型服务。现有本地翻译适配器保留 `yi/domain/llm.py` 的兼容生命周期；Web UI 仍采用单个活动本地翻译模型。TTS、ASR、总结模型及通用 GPU 多模型驻留管理未在本次接入。

`ram_bytes/vram_bytes` 是插件描述信息，目前资源准入执行请求槽位上限，不自动推断显存占用，也不保证任意多个模型同时常驻。后续应根据实际模型测量接入多维预算和空闲卸载。

## 保留的边界

- 大量历史 Job 当前仍在启动时完整加载；元信息懒加载/LRU 未实施。
- 尚未合并短段为批量模型请求，避免未经验证的译文回填改变版面与语义。
- 暂停可能需要等待正在运行的单页原生解析结束；宿主超时退出会清理所拥有的进程树。
- `job_done` 保留原兼容语义，块失败数由 stats.failed 表达。未来分析阶段应检查失败和缺失内容，不能仅以 job_done 推断全文成功。
- 当前性能报告明确区分模拟调度测试和真实模型测试，不能将模拟加速比解释为任意 GPU 的 tokens/s 提升。
