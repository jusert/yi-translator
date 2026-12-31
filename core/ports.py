"""协议契约与数据模型 (ports)。

本模块只依赖 Python 标准库，定义两个内核之间的"接缝"。任何实现这些协议的
对象都可以被替换进来，而不影响另一端。这是可插拔/可组合的基础。

约定
----
* 所有"块"都用一个普通 ``dict`` 表示（见 :class:`Block` 的形状说明），这样
  Web 层持久化到 job.json 的结构与内核之间无需转换。
* 协议用 ``typing.Protocol`` 表达，不要求继承；duck typing 即可满足。
* 异步方法统一用 ``async def``，便于内核在 IO（渲染 / LLM 流式）上并发。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Mapping, Protocol, Sequence, TypedDict, runtime_checkable


# --------------------------------------------------------------------------- 数据模型


class Block(TypedDict, total=False):
    """一个可翻译的文本/表格块。

    这是 Web 层持久化结构与内核之间的公共数据契约。字段含义：

    ``id``        块唯一 id（形如 ``p3b2``）
    ``page``      页码，从 1 开始
    ``src``       源文本
    ``kind``      ``text`` / ``heading`` / ``table``
    ``bbox``      归一化到 [0,1] 的左上角/右下角坐标 ``[x0,y0,x1,y1]``
    ``size``      归一化字号
    ``translate`` 是否需要翻译（数字/公式/URL 等为 False，原样保留）
    ``table``     表格结构 ``{rows, cols, cells:[{r,c,src,dst,translate,head,...}]}``
    ``status``    ``pending`` / ``streaming`` / ``done`` / ``error``
    ``dst``       译文
    ``cached``    是否命中缓存
    ``error``     错误信息
    ``kept``      是否作为"不翻译"保留块处理
    """

    id: str
    page: int
    src: str
    kind: str
    bbox: list[float]
    size: float
    translate: bool
    table: dict[str, Any]
    status: str
    dst: str
    cached: bool
    error: str
    kept: bool


@dataclass
class PageBlocks:
    """单页解析结果：页面元数据 + 该页的块列表。

    ``meta`` 至少应包含 ``no``（页码）、``width``/``height``（渲染像素尺寸）、
    ``ocr``（是否走了 OCR）、``figures``（图区 bbox 列表）。具体内容由解析器
    决定，调度内核不读取这些字段——它们供 Web 层渲染页面图像/定位使用。
    """

    no: int
    blocks: list[Block] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class TranslationResult:
    """单个块的翻译结果。"""

    dst: str
    cached: bool = False
    kept: bool = False
    error: str | None = None


# --------------------------------------------------------------------------- 事件


EventType = str
class EventSink(Protocol):
    """事件回调：sink(type_, **payload)，与 Job.emit 一致。"""

    def __call__(self, type_: str, **payload: Any) -> None: ...


"""事件回调：(事件类型, **负载) -> None。

调度内核通过它发出 ``start`` / ``delta`` / ``done`` / ``fail`` / ``cell`` 事件；
Web 层把回调接到 Job 的 SSE 广播，离线脚本可以换成 print 或收集到列表。
内核不关心事件如何被消费。
"""


@runtime_checkable
class TranslationEventSink(Protocol):
    """对象形式事件接收器（:class:`EventSink` 的函数形式等价物）。"""

    def emit(self, type_: str, **payload: Any) -> None: ...


# --------------------------------------------------------------------------- 解析器协议


@runtime_checkable
class DocumentParser(Protocol):
    """文档解析内核契约：打开一份文档，逐页产出 :class:`PageBlocks`。

    实现要点
    --------
    * 支持 ``with parser.open(path) as doc:`` 上下文管理；``pages()`` 是生成器。
    * ``pages()`` 可以只产出尚未解析的页（增量），由实现自行决定；每页至少
      要给出 ``src`` 与 ``translate`` 字段的可翻译块。
    * 不依赖 LLM、不依赖 Web 框架、不写 data/ 目录。
    """

    def open(self, path: str) -> "DocumentParserContext": ...


class DocumentParserContext(Protocol):
    """``parser.open()`` 返回的上下文对象。"""

    @property
    def page_count(self) -> int: ...

    def pages(self) -> Iterator[PageBlocks]: ...

    def close(self) -> None: ...

    def __enter__(self) -> "DocumentParserContext": ...

    def __exit__(self, *exc: Any) -> None: ...


# --------------------------------------------------------------------------- 翻译后端协议


@runtime_checkable
class TranslationBackend(Protocol):
    """翻译后端契约：把一段文本流式翻译成目标语言。

    这是最关键的替换点。换模型/换服务商（本地 llama.cpp、云端 API、Mock）
    只需实现这一个协议。

    ``model_id``      用于缓存键隔离，标识当前后端的模型/版本。
    ``ensure_ready``  惰性初始化（如拉起本地服务），幂等。
    ``translate_stream`` 流式翻译；每产出一段增量调用 ``on_delta``，返回完整译文。
    ``split_chunks``  可选；长文本分块策略。缺省时调度内核按标点分句。
    """

    @property
    def model_id(self) -> str: ...

    async def ensure_ready(self) -> None: ...

    async def translate_stream(
        self,
        text: str,
        target: str,
        terms: Sequence[Mapping[str, str]],
        on_delta: Callable[[str], Any],
        *,
        context: str | None = None,
    ) -> str: ...

    def split_chunks(self, text: str, max_len: int = 650) -> list[str]: ...


# --------------------------------------------------------------------------- 缓存 / 术语表协议


@runtime_checkable
class TranslationCache(Protocol):
    """译文缓存契约。缓存键由源文、目标语言、术语表哈希、模型 id 共同决定。"""

    def make_key(self, src: str, target: str, gl_hash: str, model_id: str) -> str: ...

    def get(self, key: str) -> str | None: ...

    def put(self, key: str, src: str, dst: str, model_id: str) -> None: ...


@runtime_checkable
class Glossary(Protocol):
    """术语表契约：提供术语对与用于缓存键的稳定哈希。"""

    def terms(self) -> list[dict[str, str]]: ...

    def hash(self) -> str: ...


# --------------------------------------------------------------------------- 调度策略


@dataclass
class DispatchPolicy:
    """调度策略：并发与重试的可调参数。

    既可以由配置文件注入，也可用默认值直接运行。把它从调度内核抽成数据对象，
    便于在同一套内核上组合出"高并发/低重试"或"低并发/高容错"等不同行为。
    """

    concurrency: int = 2
    """每篇文档内并发翻译的块数。"""

    transient_retries: int = 2
    """临时性错误（网络抖动/超时/5xx）的重试次数。"""

    retry_base_delay: float = 1.2
    """重试退避基数（秒），指数退避 base * 2**(n-1)。"""

    split_retry_min_len: int = 80
    """输出截断时，短于此长度的块不再尝试切分重试。"""

    use_cache: bool = True
    """是否读取/写入译文缓存。"""

    def __post_init__(self) -> None:
        self.concurrency = max(1, int(self.concurrency))
        self.transient_retries = max(0, int(self.transient_retries))


# --------------------------------------------------------------------------- 调度内核协议


@runtime_checkable
class TranslationScheduler(Protocol):
    """翻译调度内核契约：把页里的块调度翻译，通过事件回调回报进度。"""

    async def translate_page(
        self,
        page: PageBlocks,
        target: str,
        *,
        on_event: EventSink | None = None,
        policy: DispatchPolicy | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> list[TranslationResult]: ...
