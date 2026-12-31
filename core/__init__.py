"""Reusable kernel; importing it never loads PDF, web or model adapters."""
from importlib import import_module

_EXPORTS = {
    **dict.fromkeys(("Block", "DocumentParser", "PageBlocks", "TranslationBackend",
                     "TranslationEventSink", "TranslationResult", "DispatchPolicy"), "ports"),
    **dict.fromkeys(("MuPdfParser", "parse_document"), "parsing"),
    **dict.fromkeys(("LlmBackend", "Glossary", "NullGlossary", "LlmCache"), "adapters"),
    "TranslationScheduler": "scheduling",
    **dict.fromkeys(("KernelRuntime", "ConcurrencyGate", "RuntimeStats", "map_bounded"), "runtime"),
    **dict.fromkeys(("Pipeline", "Channel", "Packet", "PipelineContext", "FuncStage",
                     "AggregateStage", "Sink", "FanOut"), "pipeline"),
    "ModelRuntime": "model_runtime",
    "RuntimeRegistry": "registry",
    "RuntimeSpec": "registry",
    "OpenAIBackend": "backends",
}
__all__ = list(_EXPORTS) + ["TranslationSchedulerPort"]


def __getattr__(name):
    if name == "TranslationSchedulerPort":
        return import_module(".ports", __name__).TranslationScheduler
    if name not in _EXPORTS:
        raise AttributeError(name)
    value = getattr(import_module("." + _EXPORTS[name], __name__), name)
    globals()[name] = value
    return value
