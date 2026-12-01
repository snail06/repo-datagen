"""冒烟测试：构造一个临时 git 仓库，跑通 提交记录 → 清洗 → SFT 导出，以及 Harbor 渲染与校验。"""
import json
import subprocess
from pathlib import Path

from datagen.core.pipeline import Pipeline
from datagen.core.schema import Sample
from datagen.exporters.harbor import render_task, validate_task_dir


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def make_repo(root: Path) -> Path:
    repo = root / "demo"
    (repo / "tests").mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (repo / "tests/test_calc.py").write_text("from calc import add\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init project with calculator")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n")
    (repo / "tests/test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fix add returning difference instead of sum, add mul")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n\n\ndef sub(a, b):\n    return a - b\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add sub function to calculator module")
    return repo


def test_sft_pipeline(tmp_path):
    repo = make_repo(tmp_path)
    cfg = {
        "name": "smoke", "output_dir": str(tmp_path / "out"),
        "sources": [{"type": "git", "repos": [{"path": str(repo), "test_cmd": "pytest -q"}]}],
        "generators": [{"type": "commit_history", "max_changed_lines": 100}],
        "processors": [{"type": "length_filter", "min_chars": 10}, {"type": "secret_filter"},
                       {"type": "python_syntax_check"}, {"type": "exact_dedup"}, {"type": "minhash_dedup"}],
        "exporters": [{"type": "sft_jsonl", "format": "messages", "val_ratio": 0}],
    }
    report = Pipeline(cfg).run()
    train = tmp_path / "out/smoke/export/sft_jsonl/train.jsonl"
    rows = [json.loads(l) for l in train.read_text().splitlines()]
    assert rows and rows[0]["messages"][-1]["role"] == "assistant"
    assert report["funnel"][0]["stage"] == "generate"
    kinds = {r["meta"]["kind"] for r in rows}
    assert kinds == {"code_edit", "commit_message"}


def test_harbor_render(tmp_path):
    repo = make_repo(tmp_path)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD~1"], capture_output=True, text=True).stdout.strip()
    s = Sample(kind="code_edit", problem="add() returns the difference of its arguments instead of the sum; fix it.",
               reference="--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n",
               verifier={"type": "tests", "test_cmd": "pytest -q"},
               context={"test_files_after": {"tests/test_calc.py": "def test_x():\n    assert True\n"}},
               source={"repo": "demo", "repo_path": str(repo), "commit": head, "parent": head + "~1",
                       "generator": "commit_history"})
    d = render_task(s, tmp_path / "task", materialize_repo=True)
    assert validate_task_dir(d) == []
    assert (d / "environment/repo/calc.py").read_text().count("a - b") == 1
    s.verifier = None
    d2 = render_task(s, tmp_path / "task2")
    assert any("测试命令" in e for e in validate_task_dir(d2))
