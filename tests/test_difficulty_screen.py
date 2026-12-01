import json

from datagen.core.schema import Sample
from datagen.evidence.trial import TrialRun
from datagen.screening.screen import (DifficultyScreen, classify_rate,
                                       policy_route, wilson_interval)
from datagen.screening.solvers import ScriptedSolver


class RewardRunner:
    def __init__(self, rewards):
        self.rewards = list(rewards)

    def build(self, task_dir, tag=None):
        return "fake-image", ""

    def run(self, task_dir, image, *, patch, root, timeout=600, use_solution=False,
            require_observation=True):
        reward = self.rewards.pop(0) if self.rewards else 0
        return TrialRun(ok=reward >= 1, reward=float(reward), outcomes={}, valid=False,
                        exit_code=0, image=image)


def sample():
    return Sample(kind="bug_fix", problem="fix", reference="x",
                  source={"repo": "demo", "commit": "a" * 40})


def test_buckets_and_policy():
    assert classify_rate(0) == "unsolved"
    assert classify_rate(0.2) == "hard"
    assert classify_rate(0.5) == "medium"
    assert classify_rate(0.9) == "easy"
    assert classify_rate(1) == "trivial"
    assert policy_route("unsolved") == "reserve"
    assert policy_route("trivial") == "sft_only"
    assert policy_route("medium") == "rl"
    assert policy_route("unmeasured") == "keep"


def test_wilson_interval():
    low, high = wilson_interval(1, 3)
    assert 0 <= low < 1 / 3 < high <= 1


def test_screen_hard(tmp_path):
    task = tmp_path / "task"
    task.mkdir()
    screen = DifficultyScreen(ScriptedSolver(["ok"] * 5),
                              RewardRunner([1, 0, 0, 0, 0]), k=5, workdir=tmp_path / "screen")
    result = screen.run(task, sample(), image="fake")
    assert result["level"] == "hard"
    assert result["pass_rate"] == 1 / 5
    assert result["policy"] == "rl"
    assert (task / "tests/difficulty.json").is_file()


def test_screen_unsolved_and_trivial(tmp_path):
    task = tmp_path / "task"
    task.mkdir()
    result = DifficultyScreen(ScriptedSolver(["ok"] * 3), RewardRunner([0, 0, 0]),
                              k=3, workdir=tmp_path / "screen").run(task, sample(), "fake")
    assert result["level"] == "unsolved" and result["policy"] == "reserve"
    result = DifficultyScreen(ScriptedSolver(["ok"] * 3), RewardRunner([1, 1, 1]),
                              k=3, workdir=tmp_path / "screen2").run(task, sample(), "fake")
    assert result["level"] == "trivial" and result["policy"] == "sft_only"


def test_screen_infra_is_unmeasured(tmp_path):
    task = tmp_path / "task"
    task.mkdir()
    s = sample()
    result = DifficultyScreen(ScriptedSolver(["infra"] * 3), RewardRunner([0, 0, 0]),
                              k=3, workdir=tmp_path / "screen").run(task, s, "fake")
    assert result["level"] == "unmeasured"
    assert result["policy"] == "keep"
    assert s.alive
    assert result["infra_errors"] == 3
