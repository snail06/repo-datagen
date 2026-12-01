"""蒸馏流程测试：用假教师模型验证 拒绝采样 → 通过率 → 偏好对 → 导出。"""
import json
from pathlib import Path

import datagen.plugins  # noqa: F401
from datagen.core.context import Context
from datagen.core.registry import build
from datagen.core.schema import Sample


class FakeTeacher:
    model = "fake-teacher"

    def chat(self, messages, n=1, **kw):
        answers = ["思路……所以答案是 \\boxed{4}", "答案是 \\boxed{5}", "\\boxed{4}", "\\boxed{3}"]
        return [{"content": a, "reasoning": "先算 2+2", "logprobs": None, "finish_reason": "stop"}
                for a in answers[:n]]


def test_teacher_sampling(tmp_path: Path):
    ctx = Context(workdir=tmp_path)
    ctx._llms["teacher"] = FakeTeacher()
    samples = [Sample(kind="math", problem="2+2=?", reference="4", verifier={"type": "exact_match"}),
               Sample(kind="math", problem="1+1=?", reference="2", verifier={"type": "exact_match"})]
    proc = build("processor", {"type": "teacher_sampling", "n": 4, "keep_rejected": True, "workers": 2}, ctx)
    proc.process(samples)
    ok, bad = samples
    assert ok.alive and ok.labels["teacher_pass_rate"] == 0.5 and ok.context["rejected"]
    assert bad.dropped == "distill:no_passing_response"

    exp = build("exporter", {"type": "sft_jsonl", "format": "preference", "val_ratio": 0}, ctx)
    exp.export([ok], tmp_path / "pref")
    row = json.loads((tmp_path / "pref/train.jsonl").read_text().splitlines()[0])
    assert row["chosen"][0]["content"].endswith("\\boxed{4}") and "5" in row["rejected"][0]["content"]

    exp2 = build("exporter", {"type": "sft_jsonl", "reasoning": "think_tags", "val_ratio": 0}, ctx)
    exp2.export([ok], tmp_path / "sft")
    row = json.loads((tmp_path / "sft/train.jsonl").read_text().splitlines()[0])
    assert row["messages"][-1]["content"].startswith("<think>")
