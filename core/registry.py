"""Lazy capability registry. Model dependencies are imported only when selected.

Memory requirements are descriptive, measured plugin configuration; admission in
this release enforces request slots. Multiple local GPU models still require an
explicit deployment memory budget rather than guessing from weight file sizes.
"""
from dataclasses import dataclass
from typing import Callable
from .model_runtime import ModelRuntime


@dataclass(frozen=True)
class RuntimeSpec:
    id: str
    capabilities: tuple[str, ...]
    model_version: str
    device: str = 'cpu'
    max_inflight: int = 1
    ram_bytes: int | None = None
    vram_bytes: int | None = None


class RuntimeRegistry:
    def __init__(self):
        self._specs = {}
        self._factories = {}
        self._instances = {}

    def register(self, spec: RuntimeSpec, factory: Callable):
        if spec.id in self._specs:
            raise ValueError('重复 runtime: '+spec.id)
        if spec.max_inflight < 1 or not spec.capabilities:
            raise ValueError('runtime 必须声明能力和正数并发上限')
        self._specs[spec.id] = spec
        self._factories[spec.id] = factory

    def get(self, runtime_id):
        if runtime_id not in self._instances:
            spec = self._specs[runtime_id]
            self._instances[runtime_id] = ModelRuntime(self._factories[runtime_id](), spec.max_inflight)
        return self._instances[runtime_id]

    def resolve(self, capability, preferred=None):
        matches = [s.id for s in self._specs.values() if capability in s.capabilities]
        if preferred is not None:
            if preferred not in matches:
                raise ValueError('所选 runtime 不提供能力: '+capability)
            return self.get(preferred)
        if len(matches) != 1:
            raise ValueError('请明确选择提供该能力的 runtime: '+capability)
        return self.get(matches[0])

    def specs(self):
        return tuple(self._specs.values())

    async def close(self):
        import asyncio
        await asyncio.gather(*(r.close() for r in self._instances.values()))
        self._instances.clear()
