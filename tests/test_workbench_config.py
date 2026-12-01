from pathlib import Path

from datagen.workbench import clean_request, generation_config


def test_harbor_config_contains_mutations_and_orders_exporters(tmp_path):
    config = {
        "source": "demo", "ref": "HEAD", "limit": 10, "strategies": ["commits", "mutations"],
        "difficulty": "hard", "runner": "pytest", "outputs": ["sft", "harbor"],
        "generator_model": None, "model_budget": 5, "extra_extensions": [],
        "evidence": {"mode": "static", "install": "none"},
        "screening": {"enabled": False}, "selection": {},
    }
    cfg = generation_config(tmp_path / "run", config, Path("/tmp/repo"), "a" * 40)
    types = [generator["type"] for generator in cfg["generators"]]
    assert "workbench_mutations" in types
    assert cfg["exporters"][0]["type"] == "harbor_candidates"
    assert cfg["exporters"][1]["include_meta"] is True
    processors = [processor["type"] for processor in cfg["processors"]]
    assert "file_function_dedup" in processors
    assert "time_split" in processors


def test_clean_request_defaults(tmp_path):
    request = {
        "name": "demo", "operation": "generate", "source": "local", "location": str(tmp_path),
        "ref": "HEAD", "limit": 5, "strategies": ["commits"], "difficulty": "any",
        "runner": "unittest", "outputs": ["harbor"],
    }
    config = clean_request(request)
    assert config["evidence"]["mode"] in ("docker", "static")
    assert config["screening"]["enabled"] is False
    assert config["selection"]["module_max"] == 2
