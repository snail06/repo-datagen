import os
import shutil
import subprocess
from pathlib import Path

import pytest

from datagen.core.schema import Sample
from datagen.evidence.gate import EvidenceGate
from datagen.evidence.trial import DockerTrialRunner
from datagen.exporters.harbor_candidates import render


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def make_repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    (repo / "tests").mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n")
    (repo / "tests/__init__.py").write_text("")
    (repo / "tests/test_calc.py").write_text(
        "import unittest\nfrom calc import add, mul\n\n\n"
        "class CalcTests(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n"
        "    def test_mul(self):\n        self.assertEqual(mul(2, 3), 6)\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add calculator")
    commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                            capture_output=True, text=True, check=True).stdout.strip()
    return repo, commit


PATCH = ("--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n"
         "-    return a - b\n+    return a + b\n")


@pytest.mark.docker
@pytest.mark.skipif(os.environ.get("DATAGEN_DOCKER_TEST") != "1",
                    reason="set DATAGEN_DOCKER_TEST=1 to run Docker integration")
def test_docker_evidence_gate(tmp_path):
    if not shutil.which("docker"):
        pytest.skip("docker unavailable")
    repo, commit = make_repo(tmp_path)
    sample = Sample(
        kind="bug_fix", problem="add returns the difference; expected the sum.",
        reference=PATCH, verifier={"type": "tests", "test_cmd": "python -m unittest discover -v"},
        context={"buggy_files": {"calc.py": "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a * b\n"},
                 "test_files_after": {"tests/test_calc.py": (repo / "tests/test_calc.py").read_text()}},
        source={"repo": "demo", "repo_path": str(repo), "commit": commit, "generator": "workbench_mutations"},
        labels={"languages": ["Python"]})
    task = tmp_path / "task"
    render(sample, task, "unittest", install="none")
    gate = EvidenceGate(DockerTrialRunner(), trials=2, workdir=tmp_path / "evidence")
    result = gate.run(task, sample)
    assert result.status == "verified", result.reason
    assert any(name.endswith("test_add") for name in result.f2p)
    assert any(name.endswith("test_mul") for name in result.p2p)
