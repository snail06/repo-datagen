"""Difficulty screening by repeated solver sampling."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from datagen.core.schema import Sample
from datagen.evidence.trial import TrialRunner
from datagen.screening.solvers import Solver

LEVELS = ("unsolved", "hard", "medium", "easy", "trivial", "unmeasured")


def wilson_interval(passes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return 0.0, 0.0
    p = passes / n
    denominator = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denominator
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator
    return max(0.0, centre - margin), min(1.0, centre + margin)


def classify_rate(rate: float, thresholds: dict[str, float] | None = None) -> str:
    thresholds = thresholds or {"hard": 0.25, "medium": 0.75}
    if rate <= 0:
        return "unsolved"
    if rate < thresholds.get("hard", 0.25):
        return "hard"
    if rate < thresholds.get("medium", 0.75):
        return "medium"
    if rate < 1:
        return "easy"
    return "trivial"


def policy_route(level: str, policy: dict[str, str] | None = None) -> str:
    policy = policy or {"unsolved": "reserve", "trivial": "sft_only"}
    if level == "unmeasured":
        return "keep"
    if level == "unsolved":
        return policy.get("unsolved", "reserve")
    if level == "trivial":
        return policy.get("trivial", "sft_only")
    return "rl"


class DifficultyScreen:
    def __init__(self, solver: Solver, runner: TrialRunner | None = None, *,
                 k: int = 3, min_valid: int = 1, max_tasks: int = 50,
                 timeout: int = 600, thresholds: dict[str, float] | None = None,
                 policy: dict[str, str] | None = None, workdir: Path | None = None):
        self.solver = solver
        self.runner = runner
        self.k = max(1, int(k))
        self.min_valid = max(1, int(min_valid))
        self.remaining = max(0, int(max_tasks))
        self.timeout = timeout
        self.thresholds = thresholds or {"hard": 0.25, "medium": 0.75}
        self.policy = policy or {"unsolved": "reserve", "trivial": "sft_only"}
        self.workdir = Path(workdir) if workdir else None

    def run(self, task_dir: Path, sample: Sample, image: str | None = None) -> dict[str, Any]:
        task_dir = Path(task_dir)
        if self.remaining <= 0:
            return self._write(task_dir, sample, self._result("unmeasured", 0, 0, 0, "budget_exhausted"))
        self.remaining -= 1
        if image is None and self.runner is not None:
            image, _ = self.runner.build(task_dir)
        if image is None or self.runner is None:
            return self._write(task_dir, sample, self._result("unmeasured", 0, 0, 0, "runner_unavailable"))
        base = (self.workdir or (task_dir.parent.parent / "screen")) / task_dir.name
        base.mkdir(parents=True, exist_ok=True)
        passes = valid = infra = 0
        trials = []
        for attempt in range(self.k):
            solved = self.solver.solve(sample, task_dir, attempt)
            if solved.status == "infra":
                infra += 1
                trials.append({"status": "infra"})
                continue
            if solved.status != "ok":
                valid += 1
                trials.append({"status": solved.status, "reward": 0})
                continue
            patch_path = None
            if solved.patch:
                patch_path = base / f"attempt-{attempt}.patch"
                patch_path.write_text(solved.patch, "utf-8")
            trial = self.runner.run(task_dir, image, patch=patch_path, root=base / f"trial-{attempt}",
                                    timeout=self.timeout, require_observation=False)
            if trial.infra_error:
                infra += 1
                trials.append({"status": "infra", "error": trial.infra_error})
                continue
            valid += 1
            passed = bool(trial.reward is not None and trial.reward >= 1.0)
            passes += int(passed)
            trials.append({"status": "pass" if passed else "fail", "reward": trial.reward,
                           "valid": trial.valid})
        if valid < self.min_valid:
            result = self._result("unmeasured", passes, valid, infra, "insufficient_trials")
        else:
            rate = passes / valid
            level = classify_rate(rate, self.thresholds)
            result = self._result(level, passes, valid, infra, None, rate)
        result["trials"] = trials
        return self._write(task_dir, sample, result)

    def _result(self, level: str, passes: int, valid: int, infra: int,
                reason: str | None, rate: float | None = None) -> dict[str, Any]:
        if rate is None:
            rate = passes / valid if valid else None
        low, high = wilson_interval(passes, valid) if valid else (0.0, 0.0)
        return {
            "level": level,
            "pass_rate": rate,
            "passes": passes,
            "k": self.k,
            "valid": valid,
            "infra_errors": infra,
            "ci_low": low if valid else None,
            "ci_high": high if valid else None,
            "solver": getattr(self.solver, "name", "unknown"),
            "model": getattr(self.solver, "model", None),
            "policy": policy_route(level, self.policy),
            "reason": reason,
            "method": "solver_sampling_v1",
        }

    def _write(self, task_dir: Path, sample: Sample, result: dict[str, Any]) -> dict[str, Any]:
        sample.labels["difficulty"] = result
        tests = Path(task_dir) / "tests"
        tests.mkdir(parents=True, exist_ok=True)
        (tests / "difficulty.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), "utf-8")
        return result
