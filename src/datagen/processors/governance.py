"""Dataset governance: file/function dedup, instruction near-dedup, time split."""
from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import PurePosixPath

from datagen.core.base import Processor
from datagen.core.registry import register
from datagen.core.schema import Sample

TOKEN = re.compile(r"\w+", re.UNICODE)


@register("processor", "file_function_dedup")
class FileFunctionDedup(Processor):
    """Keep one task per commit/file/function and cap tasks per file."""

    def __init__(self, ctx, max_per_file: int = 1):
        super().__init__(ctx)
        self.max_per_file = max(1, int(max_per_file))

    @staticmethod
    def _paths(sample: Sample) -> list[str]:
        context = sample.context or {}
        for key in ("files", "buggy_files"):
            paths = list((context.get(key) or {}).keys())
            if paths:
                return sorted(paths)
        return []

    def process(self, samples: list[Sample]) -> list[Sample]:
        seen: set[tuple] = set()
        per_file: Counter[str] = Counter()
        for sample in samples:
            if not sample.alive:
                continue
            commit = sample.source.get("commit") or sample.source.get("parent") or ""
            paths = self._paths(sample)
            if not paths:
                continue
            function = (sample.context or {}).get("function")
            if function:
                key = (commit, paths[0], function)
                if key in seen:
                    sample.drop("dedup:file_function")
                    continue
                seen.add(key)
            else:
                key = (commit, paths[0], sample.kind)
                if key in seen:
                    sample.drop("dedup:commit_file")
                    continue
                seen.add(key)
            primary = paths[0]
            file_key = (primary, sample.kind)
            if per_file[file_key] >= self.max_per_file:
                sample.drop("dedup:file_quota")
                continue
            per_file[file_key] += 1
        return samples


def _ngrams(text: str, n: int = 5) -> set[tuple[str, ...]]:
    tokens = TOKEN.findall(text.lower())
    if len(tokens) < n:
        return {tuple(tokens)} if tokens else set()
    return {tuple(tokens[i:i + n]) for i in range(len(tokens) - n + 1)}


def jaccard(left: set, right: set) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


@register("processor", "instruction_jaccard_dedup")
class InstructionJaccardDedup(Processor):
    def __init__(self, ctx, threshold: float = 0.82, ngram: int = 5, max_compare: int = 2000):
        super().__init__(ctx)
        self.threshold = threshold
        self.ngram = ngram
        self.max_compare = max_compare

    def process(self, samples: list[Sample]) -> list[Sample]:
        kept: list[set] = []
        for sample in samples:
            if not sample.alive:
                continue
            grams = _ngrams(sample.problem, self.ngram)
            if any(jaccard(grams, other) > self.threshold for other in kept[-self.max_compare:]):
                sample.drop("dedup:instruction_near_duplicate")
                continue
            kept.append(grams)
        return samples


def _parse_date(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            return datetime.combine(date.fromisoformat(value[:10]), datetime.min.time(),
                                    tzinfo=timezone.utc)
        except ValueError:
            return None


@register("processor", "time_split")
class TimeSplit(Processor):
    """Assign train/eval by commit time; newest window is held out.

    A fixed ``split_date`` wins.  Otherwise the recent window is eval, with a
    quantile fallback so a repository whose entire history is recent (or old)
    still produces both a train and an eval split.
    """

    def __init__(self, ctx, split_date: str | None = None, recent_days: int = 90,
                 now: str | None = None, eval_fraction: float = 0.2):
        super().__init__(ctx)
        self.split_date = _parse_date(split_date) if split_date else None
        self.recent_days = int(recent_days)
        self.now = _parse_date(now) if now else datetime.now(timezone.utc)
        self.eval_fraction = min(0.9, max(0.05, float(eval_fraction)))

    def process(self, samples: list[Sample]) -> list[Sample]:
        groups = {}
        for sample in samples:
            if not sample.alive:
                continue
            source = sample.source or {}
            key = (source.get("repo_url") or source.get("repo_path") or source.get("repo") or "",
                   source.get("commit") or sample.id)
            groups.setdefault(key, []).append(sample)
        dated = []
        for key, group in groups.items():
            moments = [_parse_date(sample.source.get("date")) for sample in group]
            moment = max((moment for moment in moments if moment is not None), default=None)
            dated.append((key, group, moment))
        dates = sorted(moment for _, _, moment in dated if moment is not None)
        cutoff = self.split_date
        if cutoff is None and dates:
            recent = self.now - timedelta(days=self.recent_days)
            if any(moment >= recent for moment in dates) and any(moment < recent for moment in dates):
                cutoff = recent
            else:
                index = min(len(dates) - 1, int(len(dates) * (1 - self.eval_fraction)))
                cutoff = dates[index]
        assignments = {key: "eval" if cutoff and moment and moment >= cutoff else "train"
                       for key, _, moment in dated}
        if self.split_date is None and len(dated) > 1:
            levels = Counter(assignments.values())
            if levels.get("train", 0) == 0 or levels.get("eval", 0) == 0:
                ordered = sorted(dated, key=lambda item: (item[2] or datetime.min.replace(tzinfo=timezone.utc),
                                                          item[0]))
                split_at = max(1, min(len(ordered) - 1, int(len(ordered) * (1 - self.eval_fraction))))
                for index, (key, _, _) in enumerate(ordered):
                    assignments[key] = "train" if index < split_at else "eval"
        if self.split_date is None and len(dated) == 1:
            assignments[dated[0][0]] = "train"
        for key, group, _ in dated:
            for sample in group:
                sample.labels["split"] = assignments[key]
        return samples
