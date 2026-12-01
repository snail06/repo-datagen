"""流水线编排：Source → Generator → Processor 链（清洗/校验/蒸馏）→ Exporter。

每个阶段落盘 checkpoint，并记录漏斗统计和淘汰原因分布。
"""
from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

from .context import Context
from .registry import build
from .schema import Sample
from .utils import read_jsonl, write_jsonl


def load_config(path: str | Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


class Pipeline:
    def __init__(self, cfg: dict[str, Any]):
        import importlib

        import datagen.plugins  # noqa: F401  导入即注册所有内置插件
        for mod in cfg.get("plugins", []):   # 用户自定义插件模块
            importlib.import_module(mod)

        self.cfg = cfg
        self.name = cfg["name"]
        self.out = Path(cfg.get("output_dir", "outputs")) / self.name
        self.ctx = Context.from_config(cfg, self.out)
        self.sources = [build("source", s, self.ctx) for s in cfg.get("sources", [])]
        self.generators = [build("generator", g, self.ctx) for g in cfg.get("generators", [])]
        self.stages = [(p.get("name") or p["type"], build("processor", p, self.ctx))
                       for p in cfg.get("processors", [])]
        self.exporters = [build("exporter", e, self.ctx) for e in cfg.get("exporters", [])]
        self.resume = cfg.get("resume", True)

    # ---------- checkpoint ----------
    def _ckpt(self, idx: int, stage: str) -> Path:
        return self.out / "checkpoints" / f"{idx:02d}_{stage}.jsonl"

    def _save(self, idx: int, stage: str, samples: list[Sample]) -> None:
        write_jsonl(self._ckpt(idx, stage), (s.to_dict() for s in samples))

    def _load(self, idx: int, stage: str) -> list[Sample] | None:
        p = self._ckpt(idx, stage)
        if self.resume and p.exists():
            return [Sample.from_dict(d) for d in read_jsonl(p)]
        return None

    # ---------- run ----------
    def run(self, on_progress=None) -> dict[str, Any]:
        funnel: list[dict[str, Any]] = []
        samples = self._load(0, "generate")
        started = time.monotonic()
        if samples is None:
            samples = []
            for src in self.sources:
                for snap in src.snapshots():
                    for gen in self.generators:
                        samples.extend(gen.generate(snap))
            self._save(0, "generate", samples)
        funnel.append(self._record("generate", samples, time.monotonic() - started))
        if on_progress:
            on_progress(funnel)

        for i, (stage, proc) in enumerate(self.stages, start=1):
            cached = self._load(i, stage)
            t0 = time.time()
            samples = cached if cached is not None else proc.process(samples)
            if cached is None:
                self._save(i, stage, samples)
            funnel.append(self._record(stage, samples, time.time() - t0))
            if on_progress:
                on_progress(funnel)

        alive = [s for s in samples if s.alive]
        exports = {}
        for exp in self.exporters:
            exports[exp.plugin_name] = exp.export(alive, self.out / "export" / exp.plugin_name)

        # Exporters attach evidence/difficulty/split labels; persist the enriched view.
        write_jsonl(self.out / "final.jsonl", (s.to_dict() for s in samples))
        write_jsonl(self.out / "dropped.jsonl",
                    ({"id": s.id, "kind": s.kind, "reason": s.dropped, "source": s.source}
                     for s in samples if not s.alive))
        report = {"name": self.name, "funnel": funnel,
                  "drop_reasons": dict(Counter(s.dropped for s in samples if s.dropped)),
                  "exports": exports}
        (self.out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
        return report

    @staticmethod
    def _record(stage: str, samples: list[Sample], secs: float) -> dict[str, Any]:
        alive = sum(s.alive for s in samples)
        row = {"stage": stage, "alive": alive, "total": len(samples), "seconds": round(secs, 2)}
        print(f"[{stage:<22}] 存活 {alive:>6} / {len(samples)}  ({secs:.1f}s)")
        return row
