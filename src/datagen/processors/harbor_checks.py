"""Harbor 线专用校验：格式校验 → 判分标准校验 → 难度标定 / 筛选。"""
from __future__ import annotations

import json
import shlex
import subprocess
import tempfile
from pathlib import Path

from datagen.core.base import Processor
from datagen.core.registry import register
from datagen.core.schema import Sample
from datagen.core.utils import run_parallel
from datagen.exporters.harbor import render_task, validate_task_dir
from datagen.sandbox.workspace import prepare_workspace


@register("processor", "harbor_format_check")
class HarborFormatCheck(Processor):
    """渲染到临时目录并做静态校验；同时检查指令是否泄露参考补丁。"""

    def __init__(self, ctx, min_instruction_chars: int = 30, leak_check_lines: int = 3):
        super().__init__(ctx)
        self.min_chars, self.leak_lines = min_instruction_chars, leak_check_lines

    def process_one(self, s: Sample) -> None:
        if not s.verifier or not s.verifier.get("test_cmd"):
            s.drop("harbor_format:no_test_cmd")
            return
        if len(s.problem) < self.min_chars:
            s.drop("harbor_format:instruction_too_short")
            return
        added = [l[1:].strip() for l in (s.reference or "").splitlines()
                 if l.startswith("+") and not l.startswith("+++") and len(l.strip()) > 20]
        if sum(a in s.problem for a in added) >= self.leak_lines:
            s.drop("harbor_format:solution_leak")
            return
        with tempfile.TemporaryDirectory() as d:
            render_task(s, Path(d) / "task")
            errors = validate_task_dir(Path(d) / "task")
        if errors:
            s.labels["format_errors"] = errors
            s.drop("harbor_format:invalid")


@register("processor", "grading_check")
class GradingCheck(Processor):
    """判分标准校验（需要沙箱）：
    - 空解（不修改）必须失败：否则测试无区分度
    - 正解（应用参考补丁）必须通过
    - 各重复 repeats 次，结果不一致判为 flaky
    """

    def __init__(self, ctx, image: str = "python:3.11-slim", repeats: int = 3,
                 setup_cmd: str | None = None, workers: int = 4):
        super().__init__(ctx)
        self.image, self.repeats, self.setup_cmd, self.workers = image, repeats, setup_cmd, workers

    def _run(self, s: Sample, apply_reference: bool) -> list[bool]:
        if not s.verifier or not s.verifier.get("test_cmd"):
            return [False]
        results = []
        with prepare_workspace(s) as ws:
            if apply_reference:
                (ws / ".ref.patch").write_text(s.reference or "", "utf-8")
            script = " && ".join(filter(None, [
                self.setup_cmd,
                "git apply --unidiff-zero .ref.patch" if apply_reference else None,
                s.verifier["test_cmd"],
            ]))
            for _ in range(self.repeats):
                code, _out = self.ctx.sandbox.run(self.image, script, mounts={str(ws): "/workspace"})
                results.append(code == 0)
        return results

    def _one(self, s: Sample) -> None:
        if not s.verifier or not s.verifier.get("test_cmd"):
            s.drop("grading:no_test_cmd")
            return
        null = self._run(s, apply_reference=False)
        oracle = self._run(s, apply_reference=True)
        s.labels["grading"] = {"null": null, "oracle": oracle}
        if len(set(null)) > 1 or len(set(oracle)) > 1:
            s.drop("grading:flaky")
        elif null[0]:
            s.drop("grading:null_solution_passes")
        elif not oracle[0]:
            s.drop("grading:oracle_fails")

    def process(self, samples: list[Sample]) -> list[Sample]:
        run_parallel(self._one, [s for s in samples if s.alive], self.workers, "grading_check")
        return samples


@register("processor", "agent_calibration")
class AgentCalibration(Processor):
    """用 Harbor 跑多个 Agent/模型 k 次，统计通过率作为难度。

    command 为命令模板，占位符 {task_dir} {agent} {model} {attempts} {jobs_dir}。
    Harbor CLI 参数随版本变化，请按所用版本的文档调整模板与 _parse_rewards()。
    """

    def __init__(self, ctx, agents: list[dict], attempts: int = 4,
                 command: str = "harbor run -p {task_dir} -a {agent} -m {model} -k {attempts} --jobs-dir {jobs_dir}",
                 workers: int = 2, keep_trajectories: bool = True):
        super().__init__(ctx)
        self.agents, self.attempts, self.command = agents, attempts, command
        self.workers, self.keep_trajectories = workers, keep_trajectories

    @staticmethod
    def _parse_rewards(jobs_dir: Path) -> list[float]:
        rewards = []
        for f in jobs_dir.rglob("result.json"):
            try:
                data = json.loads(f.read_text("utf-8"))
                value = (data.get("verifier_result") or {}).get("reward")
                if value is None:
                    value = data.get("reward")
                if value is not None:
                    rewards.append(float(value if not isinstance(value, dict) else next(iter(value.values()))))
            except Exception:  # noqa: BLE001
                continue
        return rewards

    def _one(self, s: Sample) -> None:
        rates = {}
        with tempfile.TemporaryDirectory() as d:
            task_dir = Path(d) / "task"
            render_task(s, task_dir)
            for a in self.agents:
                jobs = Path(d) / f"jobs_{a['agent']}"
                cmd = self.command.format(task_dir=task_dir, agent=a["agent"], model=a.get("model", ""),
                                          attempts=self.attempts, jobs_dir=jobs)
                subprocess.run(shlex.split(cmd), capture_output=True, text=True, timeout=a.get("timeout", 7200))
                rewards = self._parse_rewards(jobs)
                rates[a.get("name", a["agent"])] = sum(r >= 1.0 for r in rewards) / max(1, len(rewards))
        s.labels["agent_pass_rates"] = rates
        s.labels["agent_pass_rate"] = sum(rates.values()) / max(1, len(rates))

    def process(self, samples: list[Sample]) -> list[Sample]:
        run_parallel(self._one, [s for s in samples if s.alive], self.workers, "agent_calibration")
        return samples


@register("processor", "difficulty_filter")
class DifficultyFilter(Processor):
    """按通过率分档并筛选。RL 通常保留中间区间；评测集剔除 100% 通过的任务。"""

    def __init__(self, ctx, key: str = "agent_pass_rate", min_rate: float = 0.0, max_rate: float = 0.95,
                 buckets: dict[str, list[float]] | None = None):
        super().__init__(ctx)
        self.key, self.min_rate, self.max_rate = key, min_rate, max_rate
        self.buckets = buckets or {"hard": [0.0, 0.25], "medium": [0.25, 0.75], "easy": [0.75, 1.01]}

    def process_one(self, s: Sample) -> None:
        rate = s.labels.get(self.key)
        if rate is None:
            return
        for name, (lo, hi) in self.buckets.items():
            if lo <= rate < hi:
                s.labels["difficulty"] = name
        if rate < self.min_rate:
            s.drop("difficulty:too_hard")
        elif rate > self.max_rate:
            s.drop("difficulty:too_easy")
