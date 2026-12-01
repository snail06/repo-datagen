"""插件基类。清洗、校验、蒸馏统一抽象为 Processor：输入一批样本，返回同一批，淘汰的打 dropped 标记。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Iterator

from .schema import RepoSnapshot, Sample, VerifyResult


class Plugin:
    plugin_name = "base"

    def __init__(self, ctx):
        self.ctx = ctx


class Source(Plugin, ABC):
    @abstractmethod
    def snapshots(self) -> Iterator[RepoSnapshot]: ...


class Generator(Plugin, ABC):
    @abstractmethod
    def generate(self, snap: RepoSnapshot) -> Iterator[Sample]: ...


class Processor(Plugin):
    """默认逐条处理；需要全局视角（去重、配比）的处理器重写 process()。"""

    def process(self, samples: list[Sample]) -> list[Sample]:
        for s in samples:
            if s.alive:
                self.process_one(s)
        return samples

    def process_one(self, s: Sample) -> None:
        raise NotImplementedError


class Exporter(Plugin, ABC):
    @abstractmethod
    def export(self, samples: list[Sample], out_dir: Path) -> dict[str, Any]: ...


class Verifier(Plugin, ABC):
    @abstractmethod
    def verify(self, sample: Sample, candidate: str) -> VerifyResult: ...
