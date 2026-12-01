"""蒸馏：教师模型采样 + 验证器拒绝采样。

- 有 verifier 的样本：只保留通过验证的回答；通过率写入 labels.teacher_pass_rate，可兼作难度标签
- 无 verifier 的样本：保留回答，交给后续 llm_judge 过滤
- keep_rejected：额外保留一个未通过的回答，导出为 DPO 偏好对（chosen=通过，rejected=未通过）
- store_logprobs：自部署教师（vLLM / SGLang）可保存 top-k logprobs，用于 logit 级蒸馏
"""
from __future__ import annotations

from datagen.core.base import Processor
from datagen.core.registry import register
from datagen.core.schema import Sample, Trajectory
from datagen.core.utils import run_parallel
from datagen.prompts import build_messages


@register("processor", "teacher_sampling")
class TeacherSampling(Processor):
    def __init__(self, ctx, llm: str = "teacher", n: int = 4, temperature: float = 0.7,
                 max_keep: int = 1, pass_threshold: float = 1.0, drop_if_none_passed: bool = True,
                 keep_rejected: bool = False, store_logprobs: bool = False, top_logprobs: int = 5,
                 system_prompt: str | None = None, workers: int = 8, max_tokens: int | None = None):
        super().__init__(ctx)
        self.llm_name, self.n, self.temperature = llm, n, temperature
        self.max_keep, self.pass_threshold = max_keep, pass_threshold
        self.drop_if_none_passed, self.keep_rejected = drop_if_none_passed, keep_rejected
        self.store_logprobs, self.top_logprobs = store_logprobs, top_logprobs
        self.system_prompt, self.workers, self.max_tokens = system_prompt, workers, max_tokens

    def _one(self, s: Sample) -> None:
        client = self.ctx.llm(self.llm_name)
        msgs = build_messages(s, self.system_prompt)
        params: dict = {"temperature": self.temperature}
        if self.max_tokens:
            params["max_tokens"] = self.max_tokens
        if self.store_logprobs:
            params.update(logprobs=True, top_logprobs=self.top_logprobs)
        outs = client.chat(msgs, n=self.n, **params)

        verifier = self.ctx.verifier(s.verifier) if s.verifier else None
        trajs = []
        for o in outs:
            if o.get("finish_reason") == "length":   # 被截断的回答直接丢弃
                continue
            reward = verifier.verify(s, o["content"]).score if verifier else None
            trajs.append(Trajectory(
                messages=msgs + [{"role": "assistant", "content": o["content"]}],
                model=client.model, reward=reward, reasoning=o.get("reasoning"),
                logprobs=o.get("logprobs") if self.store_logprobs else None,
                meta={"temperature": self.temperature},
            ))
        if not trajs:
            s.drop("distill:all_truncated")
            return

        if verifier:
            passed = [t for t in trajs if (t.reward or 0) >= self.pass_threshold]
            failed = [t for t in trajs if (t.reward or 0) < self.pass_threshold]
            s.labels["teacher_pass_rate"] = len(passed) / len(outs)
            if not passed:
                if self.drop_if_none_passed:
                    s.drop("distill:no_passing_response")
                return
            s.trajectories.extend(passed[: self.max_keep])
            if self.keep_rejected and failed:
                s.context["rejected"] = failed[0].messages[-1]["content"]
        else:
            s.trajectories.extend(trajs[: self.max_keep])

    def process(self, samples: list[Sample]) -> list[Sample]:
        run_parallel(self._one, [s for s in samples if s.alive], self.workers, "teacher_sampling")
        return samples
