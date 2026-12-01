import json
from pathlib import Path

from datagen.core.schema import Sample
from datagen.evidence.gate import EvidenceGate
from datagen.evidence.trial import TrialRun

PATCH = """--- a/src/x.py
+++ b/src/x.py
@@ -1,2 +1,2 @@
 def x():
-    return 1
+    return 2
--- a/src/y.py
+++ b/src/y.py
@@ -1,2 +1,2 @@
 def y():
-    return 3
+    return 4
"""


class FakeRunner:
    def __init__(self, build_ok=True, partial_reward=0, noise_reward=0):
        self.build_ok = build_ok
        self.partial_reward = partial_reward
        self.noise_reward = noise_reward
        self.calls = []

    def build(self, task_dir, tag=None):
        return ("fake-image", "") if self.build_ok else (None, "build_failed")

    def run(self, task_dir, image, *, patch, root, timeout=600, use_solution=False,
            require_observation=True):
        self.calls.append((patch.name if patch else None, use_solution))
        if use_solution:
            reward = 1
        elif patch is None:
            reward = 0
        elif patch.name == "partial.patch":
            reward = self.partial_reward
        elif patch.name == "noise.patch":
            reward = self.noise_reward
        else:
            reward = 0
        if reward:
            outcomes = {"tests/test_x.py::test_f2p": "pass", "tests/test_x.py::test_p2p": "pass"}
        else:
            outcomes = {"tests/test_x.py::test_f2p": "fail", "tests/test_x.py::test_p2p": "pass"}
        return TrialRun(ok=bool(reward), reward=float(reward), outcomes=outcomes, valid=True,
                        exit_code=0 if reward else 1, image=image)


def make_task(tmp_path, test_source="def test_f2p():\n    assert True\n"):
    task = tmp_path / "task"
    (task / "tests/files/tests").mkdir(parents=True)
    (task / "tests/files/tests/test_x.py").write_text(test_source)
    (task / "tests/verification.json").write_text(json.dumps({
        "evidence_version": 1, "runner": "pytest",
        "required_modules": ["tests/test_x.py"]}))
    (task / "solution").mkdir()
    (task / "solution/solve.sh").write_text("#!/bin/bash\nset -e\ncd /workspace\ngit apply /solution/fix.patch\n")
    (task / "solution/fix.patch").write_text(PATCH)
    (task / "environment/repo/src").mkdir(parents=True)
    (task / "environment/repo/src/x.py").write_text("def x():\n    return 1\n")
    return task


def sample():
    return Sample(kind="bug_fix", problem="x returns the wrong value; expected 2.",
                  reference=PATCH, context={"buggy_files": {"src/x.py": "def x():\n    return 1\n"}},
                  source={"repo": "demo", "commit": "a" * 40, "generator": "workbench_mutations"})


def test_gate_verifies_and_freezes(tmp_path):
    task = make_task(tmp_path)
    gate = EvidenceGate(FakeRunner(), trials=2, workdir=tmp_path / "evidence")
    result = gate.run(task, sample())
    assert result.status == "verified"
    spec = json.loads((task / "tests/verification.json").read_text())
    assert spec["evidence_version"] == 2
    assert spec["fail_to_pass"] == ["tests/test_x.py::test_f2p"]
    assert spec["pass_to_pass"] == ["tests/test_x.py::test_p2p"]
    evidence = json.loads((task / "tests/evidence.json").read_text())
    assert evidence["nop"] and evidence["oracle"]


def test_gate_rejects_partial_canary(tmp_path):
    task = make_task(tmp_path)
    gate = EvidenceGate(FakeRunner(partial_reward=1), trials=2, workdir=tmp_path / "evidence")
    result = gate.run(task, sample())
    assert result.status == "failed"
    assert result.reason == "canary_partial_passes"


def test_gate_rejects_noise_canary(tmp_path):
    task = make_task(tmp_path)
    gate = EvidenceGate(FakeRunner(noise_reward=1), trials=2, workdir=tmp_path / "evidence")
    result = gate.run(task, sample())
    assert result.status == "failed"
    assert result.reason == "canary_noise_passes"


def test_gate_build_failure(tmp_path):
    task = make_task(tmp_path)
    gate = EvidenceGate(FakeRunner(build_ok=False), trials=2, workdir=tmp_path / "evidence")
    result = gate.run(task, sample())
    assert result.status == "failed" and result.reason == "env:build_failed"


def test_gate_skips_external_service(tmp_path):
    task = make_task(tmp_path, "import psycopg2\n")
    gate = EvidenceGate(FakeRunner(), trials=2, workdir=tmp_path / "evidence")
    result = gate.run(task, sample())
    assert result.status == "skipped" and result.reason.startswith("env:")
    assert not gate.runner.calls


def test_partial_patch_removes_one_hunk():
    partial = EvidenceGate.partial_patch(PATCH)
    assert partial
    assert partial.count("@@ ") == 1
