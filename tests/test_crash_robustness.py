from datagen.core.context import Context
from datagen.core.schema import Sample
from datagen.exporters.harbor_candidates import HarborCandidates


def test_missing_source_commit_is_skipped(tmp_path):
    ctx = Context(workdir=tmp_path)
    sample = Sample(kind="bug_fix", problem="fix", reference="--- a/x\n+++ b/x\n",
                    verifier={"type": "tests", "test_cmd": "pytest -q"},
                    context={"test_files_after": {"tests/test_x.py": "def test_x(): pass\n"}},
                    source={"repo": "demo", "repo_path": str(tmp_path)})
    summary = HarborCandidates(ctx, "pytest", evidence={"mode": "static"}).export([sample], tmp_path / "out")
    assert summary["num_tasks"] == 0
    assert summary["skipped"]["no_source_commit"] == 1


def test_missing_test_files_is_skipped(tmp_path):
    ctx = Context(workdir=tmp_path)
    sample = Sample(kind="bug_fix", problem="fix the broken calculation and keep other behavior",
                    reference="--- a/x\n+++ b/x\n",
                    verifier={"type": "tests", "test_cmd": "pytest -q"},
                    context={"buggy_files": {"x.py": "def x(): pass\n"}},
                    source={"repo": "demo", "repo_path": str(tmp_path), "commit": "a" * 40})
    summary = HarborCandidates(ctx, "pytest", evidence={"mode": "static"}).export([sample], tmp_path / "out")
    assert summary["num_tasks"] == 0
    assert summary["skipped"]["missing_test_files"] == 1


def test_unsupported_sample_kind_is_skipped(tmp_path):
    ctx = Context(workdir=tmp_path)
    sample = Sample(kind="commit_message", problem="message", reference="x", source={"repo": "demo"})
    summary = HarborCandidates(ctx, "pytest", evidence={"mode": "static"}).export([sample], tmp_path / "out")
    assert summary["skipped"]["no_changed_python_test"] == 1
