"""去重与去污染：精确去重 → MinHash 近似去重 → 基准评测集 n-gram 去污染。"""
from __future__ import annotations

import re
from pathlib import Path

from datagen.core.base import Processor
from datagen.core.registry import register
from datagen.core.schema import Sample

TOKEN = re.compile(r"\w+")


def _tokens(text: str) -> list[str]:
    return TOKEN.findall(text.lower())


@register("processor", "exact_dedup")
class ExactDedup(Processor):
    def process(self, samples: list[Sample]) -> list[Sample]:
        seen: set[str] = set()
        for s in samples:
            if not s.alive:
                continue
            fp = s.kind + s.fingerprint()
            if fp in seen:
                s.drop("dedup:exact")
            seen.add(fp)
        return samples


@register("processor", "minhash_dedup")
class MinHashDedup(Processor):
    def __init__(self, ctx, threshold: float = 0.85, num_perm: int = 128, shingle: int = 5):
        super().__init__(ctx)
        self.threshold, self.num_perm, self.shingle = threshold, num_perm, shingle

    def process(self, samples: list[Sample]) -> list[Sample]:
        from datasketch import MinHash, MinHashLSH

        lsh = MinHashLSH(threshold=self.threshold, num_perm=self.num_perm)
        for s in samples:
            if not s.alive:
                continue
            toks = _tokens(s.text())
            grams = {" ".join(toks[i:i + self.shingle]) for i in range(max(1, len(toks) - self.shingle + 1))}
            mh = MinHash(num_perm=self.num_perm)
            for g in grams:
                mh.update(g.encode())
            key = f"{s.kind}:{s.id}"
            if any(k.startswith(s.kind + ":") for k in lsh.query(mh)):
                s.drop("dedup:near_duplicate")
            else:
                lsh.insert(key, mh)
        return samples


@register("processor", "decontaminate")
class Decontaminate(Processor):
    """与评测集（每行一条文本或 jsonl 的任意字段）做 n-gram 重叠检测，命中即淘汰。"""

    def __init__(self, ctx, benchmark_files: list[str], ngram: int = 13):
        super().__init__(ctx)
        self.n = ngram
        self.grams: set[str] = set()
        for f in benchmark_files:
            toks = _tokens(Path(f).read_text("utf-8", "ignore"))
            self.grams.update(" ".join(toks[i:i + ngram]) for i in range(len(toks) - ngram + 1))

    def process_one(self, s: Sample) -> None:
        toks = _tokens(s.text())
        for i in range(len(toks) - self.n + 1):
            if " ".join(toks[i:i + self.n]) in self.grams:
                s.drop("decontam:benchmark_overlap")
                return
