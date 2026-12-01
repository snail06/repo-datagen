"""插件注册表。五类插件：source / generator / processor / exporter / verifier。"""
from __future__ import annotations

from typing import Any

KINDS = ("source", "generator", "processor", "exporter", "verifier")
_REGISTRY: dict[str, dict[str, type]] = {k: {} for k in KINDS}


def register(kind: str, name: str):
    if kind not in KINDS:
        raise ValueError(f"未知插件类别: {kind}")

    def deco(cls):
        _REGISTRY[kind][name] = cls
        cls.plugin_name = name
        return cls
    return deco


def build(kind: str, spec: dict[str, Any], ctx) -> Any:
    spec = dict(spec)
    name = spec.pop("type")
    spec.pop("name", None)  # 可选的阶段别名，仅用于统计展示
    try:
        cls = _REGISTRY[kind][name]
    except KeyError:
        raise ValueError(f"未注册的 {kind} 插件 '{name}'，可用: {sorted(_REGISTRY[kind])}") from None
    return cls(ctx, **spec)


def available() -> dict[str, list[str]]:
    return {k: sorted(v) for k, v in _REGISTRY.items()}
