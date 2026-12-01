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


def test_target_and_oversample_drive_limit(tmp_path):
    config = clean_request({
        "name": "demo", "operation": "generate", "source": "demo", "ref": "HEAD",
        "target": 10, "oversample": 2.0, "quality_profile": "static",
        "strategies": ["commits", "mutations"], "difficulty": "any",
        "runner": "unittest", "outputs": ["sft"],
    })
    assert config["target"] == 10
    assert config["limit"] == 20
    assert config["quality_profile"] == "static"
    assert config["evidence"]["mode"] == "static"
    assert config["validate_harbor"] is False
    assert config["publish_harbor"] is False
    assert config["screening"]["enabled"] is False


def test_strict_requires_model(tmp_path):
    import pytest
    with pytest.raises(ValueError):
        clean_request({
            "name": "demo", "operation": "generate", "source": "demo", "ref": "HEAD",
            "target": 5, "quality_profile": "strict",
            "strategies": ["commits"], "difficulty": "any",
            "runner": "unittest", "outputs": ["sft"],
        })


def test_harbor_zip_only_contains_selected(tmp_path):
    import zipfile
    from datagen.workbench import _write_harbor_zips
    harbor = tmp_path / "export" / "harbor_candidates"
    for name in ("task-a", "task-b"):
        (harbor / name).mkdir(parents=True)
        (harbor / name / "task.toml").write_text("version = \"1.0\"\n")
    records = [
        {"name": "task-a", "selected": True, "route": "rl", "difficulty": "medium"},
        {"name": "task-b", "selected": False, "route": "reserve", "difficulty": "unsolved"},
    ]
    _write_harbor_zips(tmp_path, records, publish=True)
    with zipfile.ZipFile(tmp_path / "harbor-candidates.zip") as archive:
        assert "task-a/task.toml" in archive.namelist()
        assert "task-b/task.toml" not in archive.namelist()
    with zipfile.ZipFile(tmp_path / "harbor-rl.zip") as archive:
        assert "task-a/task.toml" in archive.namelist()


def test_profile_allowed_routes_and_selection():
    from datagen.exporters.harbor_candidates import select_tasks
    from datagen.workbench import selection_config
    assert selection_config({}, 5, "strict")["allowed_routes"] == ["rl"]
    assert "unmeasured" in selection_config({}, 5, "standard")["allowed_routes"]
    records = [{"name": "a", "route": "sft_only", "module": "m"},
               {"name": "b", "route": "rl", "module": "m"}]
    select_tasks(records, {"target": 5, "allowed_routes": ["rl"]})
    assert records[0]["selected"] is False
    assert records[0]["selection_reason"] == "route_not_deliverable"
    assert records[1]["selected"] is True


def test_delivery_summary_reports_shortfall():
    from datagen.workbench import delivery_summary
    report = {"exports": {"sft_jsonl": {"num_train": 3},
                          "harbor_candidates": {"delivered": 2, "num_rl": 2}}}
    delivery = delivery_summary({"operation": "generate", "selection": {"target": 5},
                                 "outputs": ["sft", "harbor"]}, report)
    assert delivery["sft"]["delivered"] == 3 and delivery["sft"]["shortfall"] == 2
    assert delivery["harbor"]["delivered"] == 2 and delivery["harbor"]["shortfall"] == 3
    assert delivery["harbor"]["met"] is False


def test_large_max_rounds_accepted():
    config = clean_request({
        "name": "demo", "operation": "generate", "source": "demo", "ref": "HEAD",
        "target_count": 5, "max_rounds": 20, "quality_profile": "static",
        "strategies": ["commits"], "difficulty": "any",
        "runner": "unittest", "outputs": ["sft"],
    })
    assert config["max_rounds"] == 20
