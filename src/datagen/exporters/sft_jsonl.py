"""SFT / 蒸馏数据导出：messages、alpaca、preference 三种格式，可直接用于 LLaMA-Factory、TRL、ms-swift 等。

对话来源优先级：教师轨迹（蒸馏）> 参考答案（原始数据）。
reasoning 处理：field = 写入 reasoning_content 字段；think_tags = 拼成 <think>..</think> 前缀；drop = 丢弃。
"""
from __future__ import annotations

import json
import random
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

from datagen.core.base import Exporter
from datagen.core.registry import register
from datagen.core.schema import Sample
from datagen.core.utils import write_jsonl
from datagen.prompts import build_messages


def _conversations(s: Sample, reasoning_mode: str, system: str | None) -> Iterator[tuple[list[dict], Any]]:
    if s.trajectories:
        for t in s.trajectories:
            msgs = [dict(m) for m in t.messages]
            if t.reasoning and reasoning_mode != "drop":
                if reasoning_mode == "think_tags":
                    msgs[-1]["content"] = f"<think>\n{t.reasoning}\n</think>\n\n{msgs[-1]['content']}"
                else:
                    msgs[-1]["reasoning_content"] = t.reasoning
            yield msgs, t
    elif s.reference:
        yield build_messages(s, system) + [{"role": "assistant", "content": s.reference}], None


@register("exporter", "sft_jsonl")
class SFTJsonlExporter(Exporter):
    def __init__(self, ctx, format: str = "messages", reasoning: str = "field", system_prompt: str | None = None,
                 val_ratio: float = 0.02, seed: int = 0, include_logprobs: bool = False,
                 include_meta: bool = True, train_target: int | None = None):
        super().__init__(ctx)
        assert format in ("messages", "alpaca", "preference")
        self.format, self.reasoning, self.system = format, reasoning, system_prompt
        self.val_ratio, self.seed = val_ratio, seed
        self.include_logprobs, self.include_meta = include_logprobs, include_meta
        self.train_target = train_target

    def _rows(self, samples: list[Sample]) -> Iterator[dict[str, Any]]:
        for s in samples:
            meta = {"id": s.id, "kind": s.kind, "source": s.source,
                    "labels": {k: v for k, v in s.labels.items() if k != "errors"}}
            for msgs, traj in _conversations(s, self.reasoning, self.system):
                if self.format == "messages":
                    row: dict[str, Any] = {"messages": msgs}
                elif self.format == "alpaca":
                    user = next(m["content"] for m in msgs if m["role"] == "user")
                    sys = next((m["content"] for m in msgs if m["role"] == "system"), None)
                    row = {"instruction": user, "input": "", "output": msgs[-1]["content"]}
                    if sys:
                        row["system"] = sys
                else:  # preference
                    rejected = s.context.get("rejected")
                    if not rejected:
                        continue
                    row = {"prompt": msgs[:-1], "chosen": [msgs[-1]],
                           "rejected": [{"role": "assistant", "content": rejected}]}
                if self.include_logprobs and traj is not None and traj.logprobs:
                    row["teacher_logprobs"] = traj.logprobs
                if traj is not None:
                    meta = {**meta, "teacher": traj.model, "reward": traj.reward}
                if self.include_meta:
                    row["meta"] = meta
                yield row

    def export(self, samples: list[Sample], out_dir: Path) -> dict[str, Any]:
        samples = [sample for sample in samples if sample.alive]
        explicit = any((sample.labels or {}).get("split") in ("train", "eval") for sample in samples)
        if explicit:
            train, val = [], []
            for sample in samples:
                rows = list(self._rows([sample]))
                (val if (sample.labels or {}).get("split") == "eval" else train).extend(rows)
        else:
            groups = {}
            for sample in samples:
                key = (sample.source.get("repo_url") or sample.source.get("repo_path")
                       or sample.source.get("repo"), sample.source.get("commit") or sample.id)
                rows = list(self._rows([sample]))
                if rows:
                    groups.setdefault(key, []).extend(rows)
            keys = list(groups)
            random.Random(self.seed).shuffle(keys)
            val_keys = set()
            if len(keys) > 1 and self.val_ratio > 0:
                target = sum(map(len, groups.values())) * self.val_ratio
                first = min(keys, key=lambda key: abs(len(groups[key]) - target))
                val_keys.add(first)
                size = len(groups[first])
                for key in keys:
                    if key in val_keys or len(val_keys) == len(keys) - 1:
                        continue
                    new_size = size + len(groups[key])
                    if abs(new_size - target) < abs(size - target):
                        val_keys.add(key)
                        size = new_size
            val = [row for key in keys if key in val_keys for row in groups[key]]
            train = [row for key in keys if key not in val_keys for row in groups[key]]
        eligible = len(train)
        if self.train_target is not None:
            train = train[:self.train_target]
        out_dir.mkdir(parents=True, exist_ok=True)
        write_jsonl(out_dir / "train.jsonl", train)
        val_path = out_dir / "val.jsonl"
        if val:
            write_jsonl(val_path, val)
        else:
            val_path.unlink(missing_ok=True)
        card = {
            "format": self.format, "reasoning": self.reasoning,
            "num_train": len(train), "num_val": len(val),
            "eligible_train": eligible,
            "kinds": dict(Counter(s.kind for s in samples)),
            "repos": dict(Counter(s.source.get("repo") for s in samples)),
            "teachers": dict(Counter(t.model for s in samples for t in s.trajectories)),
            "generators": dict(Counter(s.source.get("generator") for s in samples)),
        }
        (out_dir / "dataset_card.json").write_text(json.dumps(card, ensure_ascii=False, indent=2), "utf-8")
        return card
