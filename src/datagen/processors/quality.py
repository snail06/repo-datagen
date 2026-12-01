"""LLM-as-judge 质量打分。成本较高，应放在规则清洗和去重之后。"""
from __future__ import annotations

import json
import re

from datagen.core.base import Processor
from datagen.core.registry import register
from datagen.core.schema import Sample
from datagen.core.utils import run_parallel

RUBRIC = """请评估下面这条训练样本的质量，按 1-5 分打分：
5 = 指令清晰、回答正确完整、对训练有价值；3 = 可用但有瑕疵；1 = 错误、无意义或指令与回答不匹配。
只输出 JSON：{{"score": <1-5>, "reason": "<一句话>"}}

[指令]
{problem}

[回答]
{answer}"""


@register("processor", "llm_judge")
class LLMJudge(Processor):
    def __init__(self, ctx, llm: str = "judge", threshold: float = 3.5, workers: int = 8, max_chars: int = 8000):
        super().__init__(ctx)
        self.llm_name, self.threshold, self.workers, self.max_chars = llm, threshold, workers, max_chars

    def _one(self, s: Sample) -> None:
        answer = s.trajectories[0].messages[-1]["content"] if s.trajectories else (s.reference or "")
        prompt = RUBRIC.format(problem=s.problem[: self.max_chars], answer=answer[: self.max_chars])
        raw = self.ctx.llm(self.llm_name).chat([{"role": "user", "content": prompt}], temperature=0)[0]["content"]
        m = re.search(r"\{.*\}", raw, re.S)
        score = float(json.loads(m.group(0))["score"]) if m else 0.0
        s.labels["judge_score"] = score
        if score < self.threshold:
            s.drop("quality:low_judge_score")

    def process(self, samples: list[Sample]) -> list[Sample]:
        run_parallel(self._one, [s for s in samples if s.alive], self.workers, "llm_judge")
        return samples
