import json

from datagen.core.pipeline import Pipeline
from datagen.workbench import generation_config, make_demo


def test_demo_pipeline_generates_sft_with_labels(tmp_path):
    repo = tmp_path / "demo"
    make_demo(repo)
    commit = __import__("subprocess").run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
        check=True).stdout.strip()
    root = tmp_path / "run"
    config = {
        "name": "demo-run", "source": "demo", "ref": "HEAD", "limit": 20,
        "strategies": ["commits", "mutations"], "difficulty": "any", "runner": "unittest",
        "outputs": ["sft"], "generator_model": None, "model_budget": 1,
        "extra_extensions": [], "evidence": {"mode": "static", "install": "none"},
        "screening": {"enabled": False}, "selection": {},
    }
    report = Pipeline(generation_config(root, config, repo, commit)).run()
    assert report["funnel"][0]["stage"] == "generate"
    train = root / "export/sft_jsonl/train.jsonl"
    rows = [json.loads(line) for line in train.read_text().splitlines()]
    assert rows
    labels = rows[0]["meta"]["labels"]
    assert "estimated_difficulty" in labels
    assert "split" in labels
    generated = [json.loads(line) for line in (root / "checkpoints/00_generate.jsonl").read_text().splitlines()]
    assert any(row["kind"] == "bug_fix" for row in generated)
