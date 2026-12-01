"""运行上下文：在插件之间共享 LLM 客户端、沙箱、验证器和工作目录。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .registry import build


@dataclass
class Context:
    workdir: Path
    llm_specs: dict[str, dict[str, Any]] = field(default_factory=dict)
    sandbox_spec: dict[str, Any] | None = None
    _llms: dict[str, Any] = field(default_factory=dict)
    _verifiers: dict[str, Any] = field(default_factory=dict)
    _sandbox: Any = None

    @classmethod
    def from_config(cls, cfg: dict[str, Any], workdir: Path) -> "Context":
        workdir.mkdir(parents=True, exist_ok=True)
        return cls(workdir=workdir, llm_specs=cfg.get("llms", {}), sandbox_spec=cfg.get("sandbox"))

    def llm(self, name: str):
        """按名称取 LLM 客户端，如 generator / teacher / judge。"""
        if name not in self._llms:
            from datagen.llm.client import LLMClient
            if name not in self.llm_specs:
                raise KeyError(f"配置中没有名为 '{name}' 的 llm")
            self._llms[name] = LLMClient(cache_dir=self.workdir / "llm_cache", **self.llm_specs[name])
        return self._llms[name]

    @property
    def sandbox(self):
        if self._sandbox is None:
            if not self.sandbox_spec or not self.sandbox_spec.get("enabled", False):
                raise RuntimeError("该步骤需要沙箱，请在配置中开启 sandbox.enabled")
            from datagen.sandbox.docker import DockerSandbox
            spec = {k: v for k, v in self.sandbox_spec.items() if k != "enabled"}
            self._sandbox = DockerSandbox(**spec)
        return self._sandbox

    def verifier(self, spec: dict[str, Any]):
        key = repr(sorted(spec.items()))
        if key not in self._verifiers:
            self._verifiers[key] = build("verifier", spec, self)
        return self._verifiers[key]
