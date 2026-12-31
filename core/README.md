> 0.2 版本的实际接线与边界以 [架构说明](../docs/ARCHITECTURE.md) 和 [项目 README](../README.md) 为准。下文保留早期设计与基准说明。

# 译阅内核 `core/` — 文档解析与翻译调度

这个包把「文档解析」和「翻译调度」两块逻辑，从 Web 应用和 Job 状态机里剥离出来，
做成**可复用、可组合、可插拔**的内核。Web 层（`jobs.py` / `app.py`）现在只负责
任务状态、持久化、SSE 推送和 HTTP 路由；真正的解析与翻译执行都委托给这里。

---

## 1. 为什么要拆

重构前，翻译逻辑（`_translate_block_text` / `_translate_table` / `_translate_cell_text`
等约 210 行）写死在 `jobs.py` 的 `JobManager` 里，和 Job 状态、缓存、事件强耦合：
换一个翻译后端或换一个 PDF 解析器，都得改 `JobManager`，无法单独复用。

重构后：

| 关注点 | 归属 | 是否可替换 |
| --- | --- | --- |
| PDF → 文本块（渲染/阅读顺序/表格/OCR/去重叠） | `parsing` 内核 | ✅ 实现 `DocumentParser` 即可替换 |
| 块 → 译文（分块/重试/缓存/表格/事件） | `scheduling` 内核 | ✅ 实现 `TranslationBackend` 即可替换 |
| 多文档并发 / 闸门 / 单次预热 | `runtime` 内核 | ✅ 共享 `KernelRuntime`，可调并发上限 |
| 术语表 / 译文缓存 | `adapters` | ✅ 实现 `Glossary` / `TranslationCache` 即可替换 |
| 任务状态 / 持久化 / SSE / HTTP | `jobs.py` / `app.py` | Web 层，与内核解耦 |

`jobs.py` 从 **1477 行 → 1267 行**，翻译执行细节不再散落其中；多文件并发能力
也已凝练进 `runtime` 内核，Web 层与离线脚本共享同一套并发资源。

---

## 2. 模块地图

```
core/
├── ports.py       协议契约 + 数据模型（只依赖标准库）
│   ├─ Block / PageBlocks / TranslationResult    数据模型
│   ├─ DocumentParser / DocumentParserContext    解析协议
│   ├─ TranslationBackend                        翻译后端协议 ← 关键替换点
│   ├─ TranslationCache / Glossary                缓存 / 术语表协议
│   ├─ DispatchPolicy                             并发/重试/缓存策略
│   └─ EventSink                                  事件回调
├── parsing.py     文档解析内核
│   ├─ MuPdfParser       默认解析器（包装 docparse.py，算法零改动）
│   ├─ parse_document    一次性解析便捷函数
│   └─ parse_document_async
├── adapters.py    默认适配器（包装 llm.py）
│   ├─ LlmBackend        翻译后端（llama-server）
│   ├─ Glossary / NullGlossary
│   ├─ LlmCache          SQLite 译文缓存
│   └─ LLMError/LLMTransientError/LLMTruncatedError（错误类型桥接）
├── scheduling.py  翻译调度内核（单任务）
│   └─ TranslationScheduler
│       ├─ translate_page    并发翻译一页（内部 worker 队列）
│       ├─ translate_block   翻译单块（文本/表格/保留块）
│       ├─ _translate_text   分块流式 + 截断/临时错误重试
│       └─ _translate_table  表格逐单元格翻译 + 缓存映射
├── runtime.py     共享并发资源核心（多任务）
│   ├─ ConcurrencyGate   有界并发闸门（active/peak 统计）
│   ├─ map_bounded       有界并发保序原语
│   └─ KernelRuntime     共享后端/缓存/预热 + 批量并发翻译文档
├── pipeline.py    流式流水线（多 runtime 编排）
│   ├─ Channel           有界通道 + 背压 + END 哨兵
│   ├─ FuncStage / AggregateStage / Sink / FanOut
│   └─ Pipeline          TaskGroup 结构化并发编排
└── README.md      本文档
```

数据流（两个内核彼此独立，靠 `PageBlocks` / `Block` 契约衔接）：

```
PDF 文件
  │  DocumentParser.open() → pages()
  ▼
PageBlocks { no, meta, blocks:[Block] }
  │  TranslationScheduler.translate_page() / translate_block()
  │  依赖注入：backend + glossary + cache + policy
  ▼
Block 就地更新 { dst, status, cached, ... } + 事件流 { start/delta/done/fail/cell }
```

---

## 3. 核心契约（ports.py）

### 3.1 解析协议 `DocumentParser`

```python
class DocumentParser(Protocol):
    def open(self, path: str) -> DocumentParserContext: ...

class DocumentParserContext(Protocol):
    page_count: int
    def pages(self) -> Iterator[PageBlocks]: ...   # 逐页解析，惰性产出
    def close(self) -> None: ...
```

支持 `with parser.open(path) as doc:` 上下文管理。`pages()` 是生成器，解析一页产出一页，
便于流式推进度。

### 3.2 翻译后端协议 `TranslationBackend`（最关键替换点）

```python
class TranslationBackend(Protocol):
    @property
    def model_id(self) -> str: ...            # 缓存键隔离用
    async def ensure_ready(self) -> None: ... # 惰性初始化，幂等
    async def translate_stream(
        self, text, target, terms, on_delta, *, context=None
    ) -> str: ...                              # 流式翻译，逐段 on_delta，返回全文
    def split_chunks(self, text, max_len=650) -> list[str]: ...
```

### 3.3 数据模型

- `Block`：一个可翻译块（`id/page/src/kind/bbox/size/translate/table/status/dst/cached/error/kept`）。
  与 `job.json` 持久化结构一致，**无需转换**。
- `PageBlocks`：单页结果（`no/blocks/meta`），`meta` 含 `ocr/width/height/figures` 供渲染定位。
- `TranslationResult`：单块结果（`dst/cached/kept/error`）。

### 3.4 策略 `DispatchPolicy`

```python
DispatchPolicy(
    concurrency=2,          # 每篇文档内并发块数
    transient_retries=2,    # 临时错误重试次数
    retry_base_delay=1.2,   # 指数退避基数
    split_retry_min_len=80, # 输出截断时不再切分的最小长度
    use_cache=True,         # 缓存开关
)
```

---

## 4. 默认实现与 Web 层接线

`jobs.py` 在 `JobManager.__init__` 里组装内核：

```python
from core import DispatchPolicy, Glossary, LlmBackend, LlmCache, TranslationScheduler

self.scheduler = TranslationScheduler(
    LlmBackend(),   # 翻译后端：llama-server
    Glossary(),     # 术语表：llm.get_glossary
    LlmCache(),     # 缓存：llm.cache_*（SQLite）
    error_types=_CoreErrorTypes,  # 错误类型桥接，保证重试分类一致
)
```

`_translate_block` 变成薄封装：委托内核翻译，再把 `TranslationResult` 映射回 Job 的
`stats`（blocks/cached/failed/kept）——统计口径与重构前完全一致。

事件回调直接接到 `job.emit`，所以前端 SSE 收到的事件序列（`start/delta/done/fail/cell`）
与重构前逐字一致：

```python
await self.scheduler.translate_block(
    blk, job.target_lang,
    on_event=lambda type_, **payload: job.emit(type_, **payload),
    policy=DispatchPolicy(transient_retries=TRANSIENT_RETRIES),
    should_cancel=lambda: job.status in ("paused", "deleted"),
    force=force or job.force_retranslate,
    model_id=llm.model_id_for_mode(job.model),
)
```

> 模块级 `docparse.py`（1170 行）和 `llm.py`（1130 行）保持不动，内核只是薄包装。
> 这样最大程度兼容：解析算法、缓存键规则、prompt、服务生命周期全部沿用原实现。

---

## 5. 如何替换 / 组合

### 5.1 换翻译后端（例如云端 API）

只需实现 `TranslationBackend`，不改调度内核和 Web 层：

```python
from core import TranslationScheduler, NullGlossary

class CloudBackend:
    @property
    def model_id(self): return "gpt-4o-2024"

    async def ensure_ready(self): pass

    async def translate_stream(self, text, target, terms, on_delta, *, context=None):
        # 调云端 API，逐段 await on_delta(piece)，返回完整译文
        ...

    def split_chunks(self, text, max_len=650):
        return [text[i:i+max_len] for i in range(0, len(text), max_len)]

scheduler = TranslationScheduler(CloudBackend(), NullGlossary())
```

在 `JobManager` 里把 `LlmBackend()` 换成 `CloudBackend()` 即可，其余逻辑不变。

### 5.2 换文档解析器

实现 `DocumentParser` + `DocumentParserContext`。例如接入一个 OCR 云服务：

```python
class OcrCloudParser:
    def open(self, path):
        return OcrCloudContext(path)   # 实现 page_count/pages()/close()/上下文管理

scheduler 不受影响，Web 层把 `MuPdfParser` 换成 `OcrCloudParser` 即可。
```

### 5.3 离线 / 脚本场景直接复用

不启动 Web 服务，也能用同一套内核批量翻译：

```python
import asyncio
from core import (
    MuPdfParser, parse_document, TranslationScheduler,
    LlmBackend, Glossary, LlmCache, DispatchPolicy,
)

async def main():
    pages = parse_document("paper.pdf", "/tmp/pages")   # 解析内核
    scheduler = TranslationScheduler(LlmBackend(), Glossary(), LlmCache())

    def on_event(type_, payload):
        if type_ == "done":
            print(f"{payload['id']} 已译")

    for page in pages:
        await scheduler.translate_page(
            page, "zh", on_event=on_event,
            policy=DispatchPolicy(concurrency=4),
        )
    for page in pages:
        for b in page.blocks:
            print(b["id"], "->", b["dst"])

asyncio.run(main())
```

### 5.4 组合不同策略

同一套内核，通过 `DispatchPolicy` 组合出不同行为：

```python
# 高吞吐：并发 4、少重试
fast_policy = DispatchPolicy(concurrency=4, transient_retries=1)
# 高可靠：并发 1、多重试、指数退避
safe_policy = DispatchPolicy(concurrency=1, transient_retries=4, retry_base_delay=2.0)
# 禁用缓存（强制重译）
nocache_policy = DispatchPolicy(use_cache=False)
```

---

## 6. 行为一致性保证

重构前后做了完整回归（隔离数据目录 + 隔离端口 8011/8091 + CPU 推理），结论：

| 场景 | 结果 |
| --- | --- |
| 文本翻译 16 段 | ✅ `blocks=16 cached=0 failed=0`，译文正确 |
| 缓存命中二次翻译 | ✅ `cached=16 seconds=0.0`，0.23s 完成 |
| retranslate force | ✅ 忽略缓存重新推理，`cached=0` |
| 表格翻译 | ✅ 表头/文字翻译，数值单元格 `translate=False kept=True` 原样保留 |
| SSE 事件回放 | ✅ `job/page/delta/done` 事件序列与字段一致 |
| 归档 ZIP | ✅ index.html / md / 页面图 / 原文齐全 |
| 内核单元级（Mock 后端） | ✅ 文本/缓存/重试/截断/保留块/表格/并发 6 条路径全通过 |

事件序列保持逐字一致：文本块 `start → delta× → done`，缓存命中 `start → done(cached)`，
表格 `start → cell× → done`。统计口径、缓存键规则、错误分类均与重构前相同。

---

## 7. 并发模型：从单任务调度器到多并发资源核心

> 这是本次重构中最容易误解的一点，单独说明。

### 7.1 三个现象与根因

| 现象 | 根因 | 是否重构引入 |
| --- | --- | --- |
| 两篇文档"失去并发" | `TranslationScheduler` 只调度**单篇内部**的块（`policy.concurrency` 不跨文档）；多文档并发此前散落在 Web 层，内核里没有 | 否（原本就不在内核） |
| 预热变慢 | 内核 `translate_page` 每次都调 `ensure_ready()`，重复做端口探针；且 `ctx = max(4096, 3072×PARALLEL)`，并发越大 ctx 越大、KV cache 越多 | 否（固有权衡） |
| Web 层并发"没变" | `workers = Semaphore(PARALLEL)`、`IN_JOB` 消费者队列逐行 diff 与重构前一致 | 确认未改 |

### 7.2 解决方案：`KernelRuntime` 共享资源核心

`core/runtime.py` 把并发能力本身做成内核的一等公民，提供三层可复用能力：

1. **`ConcurrencyGate`** — 有界并发闸门。``async with gate:`` 占用一个槽位，自带
   `active` / `peak` 统计，可独立用于任何限流场景。
2. **`map_bounded(items, worker, concurrency)`** — 通用有界并发原语：N 个任务最多
   `concurrency` 个在飞，结果按输入顺序返回，可取消。这就是"多文件并发"的底座。
3. **`KernelRuntime`** — 组合上面两者 + 共享 backend/glossary/cache：
   - `ensure_ready()` 幂等，**只真正预热一次**（`invalidate()` 在模型切换后失效）
   - `translate_document()` 并发翻译一篇（占一个全局槽位）
   - `translate_documents()` **并发翻译多篇**，这是多文档入口
   - `stats()` 暴露闸门峰值、在飞文档数、完成/失败数（`/api/meta.runtime`）

Web 层 `JobManager` 现在持有**一个** `KernelRuntime`，`workers` 闸门与 `scheduler`
都来自它——所以 Web 应用与任何离线调用方共享同一套并发上限与预热状态。

### 7.3 实测结论（隔离环境，CPU，PARALLEL=2 / IN_JOB=2）

- 内核层：4 篇文档并发翻译，`ensure_ready` 调用 **1 次**，后端并发峰值 **4**，
  闸门 `peak=2`，耗时从串行 ~3.6s 降到 **1.25s**。
- Web 层：两篇 PDF 同时 `retranslate`，日志显示两个任务**同时进入 processing**，
  `gate.peak=2`，最终都 done。并发真实发生，不是排队。

### 7.4 如何调大并发 / 正确调用

```python
from core import KernelRuntime, LlmBackend, Glossary, LlmCache, DispatchPolicy

rt = KernelRuntime(
    LlmBackend(), Glossary(), LlmCache(),
    max_concurrent_docs=4,              # 同时翻译最多 4 篇（对应 llama-server -np）
    policy=DispatchPolicy(concurrency=2),  # 每篇内部块并发
)
await rt.ensure_ready()                  # 一次预热，之后所有任务复用
results = await rt.translate_documents([pages_a, pages_b, pages_c], "zh")
print(rt.stats())                        # 观测并发峰值
```

调大并发的正确姿势：

- **改 `max_concurrent_docs`**（多文档并发）：同时需把 llama-server 的 `-np` 槽位
  调大——两者要一致。Web 层对应 `config.json` 的 `parallel`（环境变量
  `DOC_TRANSLATOR_PARALLEL`）。
- **改 `policy.concurrency`**（单文档内块并发）：对应 `in_job`。
- **注意预热权衡**：`-np` 越大、`ctx` 越大（`max(4096, 3072×PARALLEL)`），模型
  加载越慢。若预热时间不可接受，用 `LLAMA_CTX` 显式指定 ctx 上限。
- **不要每个任务自建 scheduler / runtime**：共享一个实例才能共享闸门和预热；
  每任务新建会把并发上限和预热次数都乘以任务数。

---

## 8. 流式流水线：把多个 runtime 串成"水管"

`core/pipeline.py` 提供把解析/翻译/分析/音频等多个 runtime 串成流式流水线的原语。
这是"边解析边翻译、译完即总结/出音频"愿望的内核实现。

### 8.1 核心抽象

| 抽象 | 作用 | 关键机制 |
| --- | --- | --- |
| `Channel` | 阶段间唯一的数据接口 | 有界队列 `put` 满则阻塞 = **背压**；END 哨兵表示流结束 |
| `FuncStage` | 函数式阶段，`fn(item, ctx) -> out` | `workers` 控制阶段内并发 |
| `AggregateStage` | 聚合阶段 | 收齐上游全部数据后一次性触发（总结/创新点） |
| `Sink` | 终点阶段 | 消费不再产出（音频播放/SSE 推送/写库） |
| `FanOut` (`pipe.tee`) | 扇出 | 一份数据广播给多个下游，各自独立背压 |
| `Pipeline` | 编排器 | `TaskGroup` 结构化并发，任一阶段失败整条取消 |

### 8.2 命名原则（重要）

**runtime = 能力阶段（parse / translate / analyze / tts），不是模型。** 模型只是阶段
内部可插拔的后端（见第 5 节 `TranslationBackend`）。解析甚至不是模型。这样：

- 换模型 → 只换后端，不动流水线结构
- 加能力（如音频/总结）→ 只加一个 Stage，不动内核

### 8.3 完整示例

```python
from core import (
    Pipeline, FuncStage, AggregateStage, Sink,
    Packet, PipelineContext, KernelRuntime,
)

pipe = Pipeline("paper")
ch_parse = pipe.channel(cap=2)   # 小缓冲 = 实时性强、背压敏感
ch_trans = pipe.channel(cap=8)
ch_audio = pipe.channel(cap=8)
ch_sum   = pipe.channel(cap=8)

# 解析阶段：逐页产出文本块（一进多出，自定义 Stage）
class ParseStage:
    name = "parse"
    async def run(self, src, out, ctx):
        async for page in src:
            for i, block in enumerate(page.payload["blocks"]):
                await out.put(Packet(ctx.job_id, i, block))
        await out.end()

pipe.add(ParseStage(), ch_parse, ch_trans)

# 翻译阶段：共享 KernelRuntime 的后端，2 worker 并发
rt = KernelRuntime(LlmBackend(), Glossary(), LlmCache())
async def translate(pkt, ctx):
    res = await rt.scheduler.translate_block(pkt.payload, "zh", ...)
    return Packet(ctx.job_id, pkt.seq, res.dst)

pipe.add(FuncStage("translate", translate, workers=2), ch_trans, ch_sum)

# 扇出：译文同时给总结和音频
pipe.tee(ch_sum, [ch_sum_in, ch_audio])

# 聚合：全部译完后才总结
pipe.add(AggregateStage("summary", lambda pkts, ctx: llm_summarize(pkts)), ch_sum_in)

# 终点：逐段合成音频并实时推送
pipe.add(Sink("tts", lambda pkt, ctx: tts_stream(pkt.payload)), ch_audio)

ctx = PipelineContext(job_id="paper-1", emit=on_event)
await pipe.run(ch_parse, [Packet("paper-1", i, page) for i, page in enumerate(pages)], ctx)
```

### 8.4 调度要点

- **流式重叠**：解析产出第 1 页 → 翻译立即开始 → 不等全篇。实测时间线
  `page1(0.0s) → 译10/译11(0.0s) → page2(0.15s)`，真正重叠。
- **背压**：`cap` 小的通道峰值被限制在 cap 内（实测 cap=2 通道峰值=2），下游慢
  不会让上游无限堆积内存。
- **并发**：每个 Stage 的 `workers` 独立配置；共享后端由 `KernelRuntime` 的
  `ConcurrencyGate` 统一限流，避免多条流水线抢爆后端。
- **聚合 vs 流式**：总结必须等全部译文（AggregateStage 收齐才触发），这是
  "水管"里的一个屏障点；音频/翻译则是纯流式。两者混用靠 tee 分开。
- **END 接力**：多 worker 消费同一通道时，END 哨兵会"接力"传递（每个 worker
  都收到一个），否则先退出的 worker 取走 END 会让其余 worker 永久阻塞。

### 8.5 落地建议

当前 `pipeline.py` 是**内核原型**（已通过端到端 + 流式 + 背压 + 并发验证），尚未
接入 Web 层。建议分阶段：
1. 先把解析→翻译接入 Pipeline，替换 `_process` 的队列（保持对外行为不变）；
2. 再加分析 Stage（总结/创新点），用 AggregateStage 等译完；
3. 最后接音频 Stage 与前端 SSE 实时推送。

---

## 9. 设计约束与已知边界

- 内核**不依赖** FastAPI / Job 状态 / `data/` 目录，可独立 import。
- 块结构用 `dict`（`Block` TypedDict 仅作类型提示），与 `job.json` 一一对应，零转换成本。
- 默认 `MuPdfParser` / `LlmBackend` 是薄包装，算法与行为完全沿用 `docparse.py` / `llm.py`。
- 扫描件 OCR 暂不识别表格网格（沿用原版限制）；该限制属于解析算法，替换解析器可解。
- 错误类型通过 `error_types` 注入；自定义后端若用自己的异常类，需提供同等的三类
  （Truncated / Transient / Permanent），否则重试分类会退化为默认内核类型。
