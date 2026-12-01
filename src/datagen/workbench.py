"""Loopback-only dataset workbench."""
from __future__ import annotations

import argparse
import contextlib
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit

from datagen.core.pipeline import Pipeline
from datagen.core.schema import Sample
from datagen.dataset_jobs import LEVELS, clean_config, clean_dataset, input_rows, model_config, test_command
from datagen.generators.workbench import git_output
from datagen.harbor_jobs import clean_harbor, harbor_clean_config
from datagen.reporting import write_reports

ASSETS = Path(__file__).with_name("web")
GENERATION_API = 3
ID = re.compile(r"[a-f0-9]{32}")
ARTIFACTS = {
    "generated.jsonl": "generated.jsonl",
    "final.jsonl": "final.jsonl",
    "cleaned.jsonl": "cleaned.jsonl",
    "train.jsonl": "export/sft_jsonl/train.jsonl",
    "val.jsonl": "export/sft_jsonl/val.jsonl",
    "dataset_card.json": "export/sft_jsonl/dataset_card.json",
    "harbor-candidates.zip": "harbor-candidates.zip",
    "harbor-rl.zip": "harbor-rl.zip",
    "harbor-rl-train.zip": "harbor-rl-train.zip",
    "harbor-cleaned.zip": "harbor-cleaned.zip",
    "harbor-summary.json": "export/harbor_cleaned/dataset_summary.json",
    "report.json": "report.json",
    "release.json": "release.json",
    "stats.json": "stats.json",
    "manifest.json": "manifest.json",
    "dropped.jsonl": "dropped.jsonl",
    "rejected.jsonl": "rejected.jsonl",
}


def read_json(path):
    return json.loads(path.read_text("utf-8"))


def save_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), "utf-8")
    temp.replace(path)


def describe_run(root, record):
    """Resolve display locations from the current data directory, including old runs."""
    result = {**record, "directory": str(root)}
    config = record.get("config", {})
    report = record.get("report") or {}
    if (config.get("operation") == "generate" and "harbor" in config.get("outputs", [])
        and record.get("status") == "completed" and not config.get("evidence")):
        result["report"] = {**report, "legacy_harbor_run": True}
    if "artifacts" in record:
        result["artifacts"] = [
            {**artifact, "path": str(root / ARTIFACTS[artifact["name"]])}
            if artifact["name"] in ARTIFACTS else artifact
            for artifact in record["artifacts"]
        ]
    return result


def preview_zip(path, task=None):
    with zipfile.ZipFile(path) as archive:
        if task is not None:
            if (not task or task in (".", "..") or any(c in task for c in "/\\\x00:")
                or f"{task}/task.toml" not in archive.namelist()):
                raise KeyError(task)
            instruction = archive.getinfo(f"{task}/instruction.md")
            with archive.open(instruction) as source:
                text = source.read(16_001)
            return dict(name=task, instruction=text[:16_000].decode("utf-8", "replace"),
                        truncated=len(text) > 16_000)
        tasks = set()
        for entry in archive.infolist():
            prefix, _, basename = entry.filename.partition("/")
            if basename == "task.toml":
                tasks.add(prefix)
        return dict(task_count=len(tasks), tasks=sorted(tasks)[:30])


PROFILES = ("strict", "standard", "static")


def evidence_config(data, outputs, profile):
    mode = data.get("evidence_mode")
    if profile == "static":
        mode = "static"
    elif mode is None:
        mode = "docker"
    if profile in ("strict", "standard") and mode != "docker":
        raise ValueError(f"{profile} 质量档要求 Docker 证据，请勿关闭证据校验")
    if mode not in ("off", "static", "docker"):
        raise ValueError("证据校验模式必须是 off、static 或 docker")
    if mode == "docker" and not shutil.which("docker"):
        raise ValueError("未找到 docker；如需仅规则清洗请选择 static 质量档")
    trials = data.get("evidence_trials", 2)
    if type(trials) is not int or not 1 <= trials <= 5:
        raise ValueError("证据重复次数须为 1 至 5")
    timeout = data.get("evidence_timeout", 600)
    if type(timeout) is not int or not 30 <= timeout <= 7200:
        raise ValueError("证据超时须为 30 至 7200 秒")
    install = data.get("evidence_install", "auto")
    if not isinstance(install, str) or len(install) > 500:
        raise ValueError("依赖安装命令无效")
    return {"mode": mode, "trials": trials, "timeout": timeout, "canaries": True,
            "require_p2p": data.get("require_p2p", True) is not False,
            "allow_external": data.get("allow_external") is True,
            "install": install or "none",
            "min_valid": trials}


def screening_config(data, profile, generator_model, target):
    requested = data.get("screen_difficulty") is True
    enabled = profile == "strict" or requested
    if profile == "static":
        enabled = False
    if enabled and not generator_model:
        raise ValueError("难度筛查需要模型：请在「生成模型」或「默认模型」中配置")
    k = data.get("screen_k", 3)
    if type(k) is not int or not 1 <= k <= 10:
        raise ValueError("难度采样次数须为 1 至 10")
    if enabled and k < 3:
        raise ValueError("难度筛查至少需要 3 次有效试验")
    max_tasks = data.get("screen_max_tasks", max(int(target or 20), 20))
    if type(max_tasks) is not int or not 1 <= max_tasks <= 200:
        raise ValueError("难度筛查任务上限须为 1 至 200")
    if target:
        max_tasks = max(max_tasks, min(200, int(target) * 4))
    return {"enabled": enabled, "k": k, "solver": "llm_patch", "llm": "solver",
            "temperature": 0.2, "min_valid": k, "max_tasks": max_tasks,
            "thresholds": {"hard": 0.25, "medium": 0.75},
            "policy": {"unsolved": "reserve", "trivial": "sft_only"}}


def selection_config(data, target, profile="standard"):
    target = data.get("target_count", data.get("selection_target", target))
    if target is not None and (type(target) is not int or not 1 <= target <= 200):
        raise ValueError("最终交付数量须为 1 至 200")
    module_max = data.get("module_max", 2)
    if type(module_max) is not int or not 1 <= module_max <= 200:
        raise ValueError("单模块上限须为 1 至 200")
    operator_max = data.get("operator_max", 5)
    if type(operator_max) is not int or not 1 <= operator_max <= 50:
        raise ValueError("单算子上限须为 1 至 50")
    allowed = {"strict": ["rl"],
               "standard": ["rl", "keep", "unmeasured"],
               "static": None}[profile]
    return {"target": target, "module_max": module_max, "operator_max": operator_max,
            "allowed_routes": allowed, "rl_eligible_only": profile == "strict"}


def check_delivery_runtime(screening_model=None):
    docker = shutil.which("docker")
    if not docker:
        raise ValueError("当前缺少 Docker，无法验收正式 Harbor 训练集")
    try:
        info = subprocess.run([docker, "info", "--format", "{{.OSType}}"], capture_output=True,
                              text=True, timeout=8, check=True)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Docker 服务不可连接，启动 Docker 后再提交正式 Harbor 任务") from None
    if info.stdout.strip() != "linux":
        raise ValueError("当前 Harbor 任务使用 Linux 镜像，请把 Docker 切换到 Linux 容器")
    if screening_model and urlsplit(screening_model["base_url"]).hostname == "api.openai.com":
        key = screening_model["api_key_env"]
        if not os.environ.get(key):
            raise ValueError(f"工作台进程未读取到模型凭据环境变量 {key}")


def clean_request(data):
    if not isinstance(data, dict):
        raise ValueError("请求必须是 JSON 对象")
    name = data.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        raise ValueError("请输入 1 至 80 个字符的数据集名称")
    operation = data.get("operation", "generate")
    if operation == "clean":
        if data.get("input_format") == "harbor":
            return harbor_clean_config(data, name.strip())
        return clean_config(data, name.strip())
    if operation != "generate":
        raise ValueError("请选择生成或清洗")
    if "generation_api" in data and data["generation_api"] != GENERATION_API:
        raise ValueError("生成页面和服务版本不匹配，请重启工作台并刷新页面")
    if data.get("generation_api") == GENERATION_API and type(data.get("target_count")) is not int:
        raise ValueError("请输入最终交付数量")
    source = data.get("source")
    if source not in ("demo", "local", "remote"):
        raise ValueError("请选择 Git 来源")
    location = data.get("location", "")
    if not isinstance(location, str) or len(location) > 2048:
        raise ValueError("仓库地址有误")
    location = location.strip()
    if source == "local" and (not Path(location).is_absolute() or not Path(location).is_dir()):
        raise ValueError("请输入本机 Git 仓库的绝对目录")
    if source == "remote":
        url = urlsplit(location)
        if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment:
            raise ValueError("请输入不带凭据或查询参数的 HTTPS Git URL")
    ref = data.get("ref", "HEAD")
    if not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,179}", ref):
        raise ValueError("请输入分支、标签或提交 SHA")
    target = data.get("target", data.get("target_count", data.get("limit", 20)))
    if type(target) is not int or not 1 <= target <= 200:
        raise ValueError("目标条数须为 1 至 200")
    oversample = data.get("oversample", 1.8)
    if type(oversample) not in (int, float) or not 1.0 <= float(oversample) <= 3.0:
        raise ValueError("过采样倍数须为 1.0 至 3.0")
    if data.get("limit") is not None:
        limit = data.get("limit")
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("候选上限须为 1 至 200")
    else:
        limit = min(200, max(1, math.ceil(target * float(oversample))))
    max_rounds = data.get("max_rounds", 3)
    if type(max_rounds) is not int or not 1 <= max_rounds <= 50:
        raise ValueError("最大补轮次数须为 1 至 50")
    profile = data.get("quality_profile", "standard")
    if profile not in PROFILES:
        raise ValueError("质量档必须是 strict、standard 或 static")
    strategies = data.get("strategies")
    if not isinstance(strategies, list) or not strategies or any(c not in ("commits", "mutations") for c in strategies):
        raise ValueError("至少选择一种生成策略")
    extensions = data.get("extra_extensions", "")
    if not isinstance(extensions, str) or len(extensions) > 240:
        raise ValueError("自定义源码后缀无效")
    extra_extensions = [part.strip().lower() for part in extensions.split(",") if part.strip()]
    if any(not re.fullmatch(r"\.[a-z0-9][a-z0-9_-]{0,23}", part) for part in extra_extensions):
        raise ValueError("自定义源码后缀以点开头，用英文逗号分隔")
    difficulty = data.get("difficulty", "any")
    if difficulty not in LEVELS:
        raise ValueError("请选择预估难度")
    runner = data.get("runner", "unittest")
    if runner not in ("unittest", "pytest"):
        raise ValueError("请选择测试框架")
    outputs = data.get("outputs", ["sft"])
    if not isinstance(outputs, list) or not outputs or any(value not in ("sft", "harbor") for value in outputs):
        raise ValueError("至少选择一种生成格式")
    generator_model = model_config(data, "generator", "allow_generator_input")
    if not generator_model and data.get("default_model"):
        # A shared default model fills generator/solver/judge roles.
        fallback = dict(data)
        fallback["generator_model"] = data.get("default_model")
        fallback["generator_url"] = data.get("default_url", "")
        fallback["generator_env"] = data.get("default_env", "OPENAI_API_KEY")
        fallback["allow_generator_input"] = data.get("allow_default_input") is True
        generator_model = model_config(fallback, "generator", "allow_generator_input")
    if generator_model:
        generator_model["sdk_max_retries"] = 0
    model_budget = data.get("model_budget", 20)
    if type(model_budget) is not int or not 1 <= model_budget <= 100:
        raise ValueError("每条生成路线的模型调用上限须为 1 至 100")
    outputs = list(dict.fromkeys(outputs))
    evidence = evidence_config(data, outputs, profile)
    screening = screening_config(data, profile, generator_model, target)
    if screening["enabled"] and evidence["mode"] != "docker":
        raise ValueError("难度筛查需要开启 Docker 证据校验")
    selection = selection_config(data, target, profile)
    if selection["target"] is not None and "harbor" in outputs:
        if evidence["mode"] != "docker":
            raise ValueError("正式 Harbor 交付需要开启 Docker 证据校验")
        if profile == "strict" and not screening["enabled"]:
            raise ValueError("strict 正式交付需要模型难度筛查")
        check_delivery_runtime(generator_model if screening["enabled"] else None)
        screening["max_tasks"] = max(screening["max_tasks"], min(200, selection["target"] * 4))
    return dict(operation="generate", name=name.strip(), source=source, location=location if source != "demo" else "",
                ref=ref if source != "demo" else "HEAD", target=target, limit=limit,
                oversample=float(oversample), max_rounds=max_rounds, quality_profile=profile,
                strategies=list(dict.fromkeys(strategies)),
                difficulty=difficulty, runner=runner, generator_model=generator_model, model_budget=model_budget,
                extra_extensions=extra_extensions, outputs=outputs,
                evidence=evidence, screening=screening, selection=selection,
                validate_harbor=profile != "static",
                verify_harbor=evidence["mode"] == "docker",
                publish_harbor="harbor" in outputs)


def make_demo(path):
    path.mkdir()
    git_output(path, "init", "-q")
    git_output(path, "config", "user.name", "Dataset Workbench")
    git_output(path, "config", "user.email", "demo@example.invalid")
    code = {"shipping_fee": 5, "loyalty_points": 2, "processing_fee": 3}
    policy = {"threshold": 50, "discount": 3, "comparison": ">"}

    def commit(message):
        expected = policy["threshold"] + code["shipping_fee"]
        if policy["comparison"] == ">=":
            expected -= policy["discount"]
        (path / "policy.py").write_text(
            f"THRESHOLD = {policy['threshold']}\nDISCOUNT = {policy['discount']}\n", "utf-8")
        (path / "pricing.py").write_text("\n\n".join(
            f"def {name}(value):\n    return value + {amount}\n" for name, amount in code.items()) +
            "\n\nfrom policy import DISCOUNT, THRESHOLD\n\n\n"
            "def checkout_total(subtotal):\n"
            f"    eligible = subtotal {policy['comparison']} THRESHOLD\n"
            "    return shipping_fee(subtotal) - (DISCOUNT if eligible else 0)\n", "utf-8")
        (path / "test_pricing.py").write_text(
            "import unittest\nimport pricing\n\n\nclass PricingTests(unittest.TestCase):\n" +
            "".join(f"    def test_{name}(self):\n        self.assertEqual("
                    f"pricing.{name}(10), {10 + value})\n" for name, value in code.items()) +
            f"    def test_checkout_boundary(self):\n        self.assertEqual(pricing.checkout_total("
            f"{policy['threshold']}), {expected})\n", "utf-8")
        git_output(path, "-c", "core.autocrlf=false", "add", "--", "pricing.py", "policy.py", "test_pricing.py")
        git_output(path, "-c", "commit.gpgsign=false", "-c", "core.hooksPath=.git/no-hooks", "commit", "-qm", message)

    commit("Add initial pricing functions and tests")
    for name, value in [("shipping_fee", 8), ("loyalty_points", 4), ("processing_fee", 6)]:
        code[name] = value
        commit(f"Correct {name} to add {value} to the input value")
    policy.update(threshold=60, discount=5, comparison=">=")
    commit("Correct checkout eligibility so subtotals of 60 or greater receive a discount of 5")


def prepare_repo(root, config):
    if config["source"] == "local":
        path = Path(config["location"]).resolve()
    else:
        path = root / "repository"
        if config["source"] == "demo":
            make_demo(path)
        else:
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
            subprocess.run(
                ["git", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
                 "clone", "--no-checkout", "--", config["location"], str(path)],
                check=True, capture_output=True, timeout=180, env=env,
            )
    if git_output(path, "rev-parse", "--is-bare-repository").strip() != "false":
        raise ValueError("请选择非 bare Git 仓库")
    ref = config["ref"]
    try:
        commit = git_output(path, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").strip()
    except subprocess.CalledProcessError:
        if config["source"] != "remote" or ref == "HEAD":
            raise ValueError("无法解析指定的 Git ref") from None
        commit = git_output(path, "rev-parse", "--verify", "--end-of-options",
                            f"refs/remotes/origin/{ref}^{{commit}}").strip()
    return path, commit


def generation_config(root, config, path, commit):
    generators = []
    history = "commits" in config["strategies"]
    mutations = "mutations" in config["strategies"]
    outputs = config.get("outputs", [])
    validate_harbor = config.get("validate_harbor", "harbor" in outputs)
    publish_harbor = config.get("publish_harbor", "harbor" in outputs)
    harbor_only = validate_harbor or outputs == ["harbor"]
    target = config.get("selection", {}).get("target") or config.get("target")
    tuning = {"limit": config["limit"], "difficulty": config["difficulty"],
              "model_budget": config.get("model_budget", 20)}
    generators.append({"type": "workbench_commits", **tuning,
                       "test_cmd": test_command(config["runner"]),
                       "defer_model": True,
                       "harbor_only": harbor_only,
                       "require_fix": harbor_only,
                       "max_per_module": max(3, target or 0),
                       "commit_offset": config.get("commit_offset", 0),
                       "extra_extensions": config.get("extra_extensions", []),
                       "include_reversions": mutations, "include_commits": history})
    if mutations:
        generators.append({"type": "workbench_mutations", **tuning, "defer_model": True,
                           "test_cmd": test_command(config["runner"]),
                           "candidate_offset": config.get("candidate_offset", 0),
                           "max_per_file": 1, "exclude_external": True,
                           "min_related_tests": 1})
    repo = {"path": str(path), "ref": commit, "name": "pricing-demo" if config["source"] == "demo" else path.name}
    if config["source"] == "remote":
        repo["url"] = config["location"]
    exporters = []
    if validate_harbor:
        exporters.append(dict(type="harbor_candidates", runner=config["runner"],
                              evidence=config.get("evidence", {"mode": "static"}),
                              screening=config.get("screening", {}),
                              selection=config.get("selection", {}),
                              publish=publish_harbor,
                              install=config.get("evidence", {}).get("install", "auto")))
    if "sft" in outputs:
        # Keep labels so SFT inherits evidence/difficulty/split; train_target caps delivery count.
        exporters.append(dict(type="sft_jsonl", include_meta=True, reasoning="drop",
                              val_ratio=0.05, train_target=target))
    processors = [{"type": "workbench_quality", "model_budget": config.get("model_budget", 20),
                   "harbor_only": harbor_only},
                  {"type": "file_function_dedup", "max_per_file": 1},
                  {"type": "instruction_jaccard_dedup", "threshold": 0.82},
                  {"type": "time_split", "recent_days": 90}]
    llms = {}
    if config.get("generator_model"):
        llms["generator"] = config["generator_model"]
        if config.get("screening", {}).get("enabled"):
            llms["solver"] = config["generator_model"]
    return dict(name=root.name, output_dir=str(root.parent), resume=False,
                plugins=["datagen.generators.workbench", "datagen.exporters.harbor_candidates",
                         "datagen.processors.workbench_quality", "datagen.processors.governance"],
                sources=[{"type": "git", "repos": [repo]}], generators=generators, exporters=exporters,
                processors=processors, llms=llms)


def _read_jsonl(path):
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]


def _append_text(source, target):
    if source.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as out:
            out.write(source.read_text("utf-8"))


def _merge_round(root, round_root):
    """Merge a refill round into the run root; return its Harbor task records."""
    for name in ("generated.jsonl", "final.jsonl"):
        _append_text(round_root / name, root / name)
    for name in ("train.jsonl", "val.jsonl"):
        _append_text(round_root / "export/sft_jsonl" / name, root / "export/sft_jsonl" / name)
    card_src = round_root / "export/sft_jsonl/dataset_card.json"
    card_dst = root / "export/sft_jsonl/dataset_card.json"
    if card_src.is_file() and not card_dst.is_file():
        card_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(card_src, card_dst)
    src = round_root / "export/harbor_candidates"
    dst = root / "export/harbor_candidates"
    dst.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        for task in src.iterdir():
            if task.is_dir():
                target = dst / task.name
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(task, target)
    summary = src / "dataset_summary.json"
    if summary.is_file():
        return json.loads(summary.read_text("utf-8")).get("tasks", [])
    return []


def _selected_names(records):
    return {record["name"] for record in records if record.get("selected", True)}


def delivery_summary(config, report):
    target = config.get("selection", {}).get("target")
    if config.get("operation") != "generate" or target is None:
        return {}
    counts = {"sft": (report["exports"].get("sft_jsonl", {}).get("num_train", 0)
                      + report["exports"].get("sft_jsonl", {}).get("num_val", 0)),
              "harbor": report["exports"].get("harbor_candidates", {}).get(
                  "delivered", report["exports"].get("harbor_candidates", {}).get("num_rl", 0))}
    return {kind: {"target": target, "qualified": counts[kind],
                   "delivered": min(counts[kind], target),
                   "shortfall": max(0, target - counts[kind]),
                   "met": counts[kind] >= target}
            for kind in config["outputs"]}


def archive_harbor_tasks(output, directory, task_names):
    if not task_names:
        return
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(task_names):
            task = directory / name
            for item in sorted(task.rglob("*")):
                if item.is_file():
                    archive.write(item, item.relative_to(directory).as_posix())


def _write_harbor_zips(root, records, publish, target=None, delivered=None):
    harbor = root / "export" / "harbor_candidates"
    selected = _selected_names(records)
    rl = {record["name"] for record in records
          if record.get("selected", True) and record.get("route") == "rl"}
    rl_training = {record["name"] for record in records
                   if record.get("selected", True) and record.get("rl_training")}
    if publish:
        archive_harbor_tasks(root / "harbor-candidates.zip", harbor, selected)
        archive_harbor_tasks(root / "harbor-rl.zip", harbor, rl)
        archive_harbor_tasks(root / "harbor-rl-train.zip", harbor, rl_training)
    release = {
        "publish": publish,
        "num_selected": len(selected),
        "num_rl": len(rl),
        "num_rl_training": len(rl_training),
        "target": target,
        "delivered": delivered,
        "target_met": None if target is None else delivered >= target,
        "tasks": [{"name": record["name"], "selected": record.get("selected", True),
                   "route": record.get("route"), "difficulty": record.get("difficulty"),
                   "verification": record.get("verification"),
                   "rl_training": record.get("rl_training", False)} for record in records],
    }
    save_json(root / "release.json", release)


class Runs:
    def __init__(self, root):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = Lock()
        self.executor = ThreadPoolExecutor(max_workers=1)
        for state in self.list():
            if state["status"] in ("running", "queued"):
                self.update(state["id"], status="failed", error="服务已重启。可用相同参数重新运行。")

    def update(self, run_id, **fields):
        with self.lock:
            path = self.root / run_id / "run.json"
            state = read_json(path) if path.exists() else {}
            state.update(fields)
            save_json(path, state)
            return state

    def list(self):
        with self.lock:
            rows = [describe_run(p, read_json(p / "run.json")) for p in self.root.iterdir()
                    if ID.fullmatch(p.name) and (p / "run.json").is_file()]
        return sorted(rows, key=lambda s: s["created"], reverse=True)

    def start(self, config):
        if config.get("input_id"):
            self.dataset_path(config["input_id"], config.get("input_format", "jsonl"))
        run_id = uuid.uuid4().hex
        (self.root / run_id).mkdir()
        state = self.update(run_id, id=run_id, config=config, status="queued",
                            created=datetime.now(timezone.utc).isoformat(), funnel=[])
        self.executor.submit(self.run, run_id, config)
        return describe_run(self.root / run_id, state)

    def dataset_path(self, run_id, input_format="jsonl"):
        root = self.root / run_id
        state = root / "run.json"
        if state.is_file() and read_json(state)["status"] == "completed":
            paths = (("harbor-candidates.zip", "harbor-rl.zip", "harbor-cleaned.zip")
                     if input_format == "harbor" else
                     ("final.jsonl", "cleaned.jsonl", "generated.jsonl", "checkpoints/00_generate.jsonl"))
            for path in paths:
                candidate = root / path
                if candidate.is_file() and candidate.stat().st_size:
                    return candidate
        raise ValueError("未找到可清洗的数据集，或数据集为空")

    def run(self, run_id, config):
        root = self.root / run_id
        self.update(run_id, status="running")
        try:
            def progress(funnel):
                self.update(run_id, funnel=funnel)

            if config["operation"] == "generate":
                path, commit = prepare_repo(root, config)
                self.update(run_id, commit=commit)
                from datagen.exporters.harbor_candidates import describe_rl_exclusions, select_tasks

                rounds = config.get("max_rounds", 1)
                scan_step = min(1000, max(30, config["limit"] * 8))
                records, round_reports, skipped = [], [], Counter()
                commit_skips = Counter()
                generated_count = 0
                empty_rounds = 0
                stop_reason = "max_rounds"
                quality = None
                report = {}
                for round_index in range(rounds):
                    round_root = root if rounds == 1 else root / f"round-{round_index + 1}"
                    round_root.mkdir(parents=True, exist_ok=True)
                    round_config = {
                        **config,
                        "commit_offset": config.get("commit_offset", 0) + round_index * scan_step,
                        "candidate_offset": config.get("candidate_offset", 0) + round_index * config["limit"],
                    }
                    pipeline = Pipeline(generation_config(round_root, round_config, path, commit))
                    report = pipeline.run(on_progress=progress)
                    if quality is None:
                        quality = pipeline.stages[0][1]
                    commit_skips.update(pipeline.generators[0].skipped_commits)
                    raw = round_root / "generated.jsonl"
                    checkpoint = round_root / "checkpoints" / "00_generate.jsonl"
                    if checkpoint.is_file():
                        checkpoint.replace(raw)
                    generated_count += len(_read_jsonl(raw))
                    empty_rounds = empty_rounds + 1 if not _read_jsonl(raw) else 0
                    harbor_round = report["exports"].get("harbor_candidates", {})
                    if round_root == root:
                        records.extend(harbor_round.get("tasks", []))
                    else:
                        records.extend(_merge_round(root, round_root))
                    skipped.update(harbor_round.get("skipped", {}))
                    round_reports.append({"round": round_index + 1, "limit": round_config["limit"],
                                          "generated": len(_read_jsonl(raw)),
                                          "num_tasks": harbor_round.get("num_tasks", 0),
                                          "num_rl": harbor_round.get("num_rl", 0),
                                          "routes": harbor_round.get("routes", {})})
                    deliverable_routes = ("rl",) if config.get("quality_profile") == "strict" else \
                        ("rl", "keep", "unmeasured")
                    delivered = sum(1 for row in records if row.get("selected", True)
                                    and row.get("route", "unmeasured") in deliverable_routes)
                    if delivered >= config["target"]:
                        stop_reason = "target_met"
                        break
                    if empty_rounds >= 2:
                        stop_reason = "supply_exhausted"
                        break
                select_tasks(records, config.get("selection", {}))
                for row in records:
                    if "rl_eligible" in row:
                        row["rl_training"] = bool(row.get("selected", False)) and row["rl_eligible"]
                deliverable_routes = ("rl",) if config.get("quality_profile") == "strict" else \
                    ("rl", "keep", "unmeasured")
                delivered = sum(1 for row in records if row.get("selected", True)
                                and row.get("route", "unmeasured") in deliverable_routes)
                if delivered >= config.get("target", 0):
                    stop_reason = "target_met"
                out = root / "export" / "harbor_candidates"
                out.mkdir(parents=True, exist_ok=True)
                summary = {
                    "num_tasks": len(records),
                    "num_rl": sum(1 for row in records
                                  if row.get("selected", True) and row.get("rl_training")),
                    "num_rl_eligible": sum(1 for row in records if row.get("rl_eligible")),
                    "num_selected": sum(1 for row in records if row.get("selected", True)),
                    "delivered": delivered,
                    "target": config.get("target"),
                    "target_met": delivered >= config.get("target", 0),
                    "shortfall": max(0, config.get("target", 0) - delivered),
                    "stop_reason": stop_reason,
                    "supply_exhausted": stop_reason == "supply_exhausted",
                    "publish": config.get("publish_harbor", True),
                    "verification": ("docker-evidence"
                                     if config.get("evidence", {}).get("mode") == "docker"
                                     else "static-only"),
                    "tasks": records,
                    "rl_exclusions": describe_rl_exclusions(records),
                    "skipped": dict(skipped),
                    "difficulty": dict(Counter(row.get("difficulty") for row in records)),
                    "routes": dict(Counter(row.get("route", "unmeasured") for row in records)),
                }
                save_json(out / "dataset_summary.json", summary)
                save_json(out / "selection.json", [
                    {"name": row["name"], "selected": row.get("selected", True),
                     "route": row.get("route"), "difficulty": row.get("difficulty"),
                     "rl_eligible": row.get("rl_eligible", False),
                     "rl_training": row.get("rl_training", False),
                     "reason": row.get("selection_reason"),
                     "rl_exclusion_reason": row.get("rl_exclusion_reason")} for row in records])
                report["exports"]["harbor_candidates"] = summary
                if report.get("exports", {}).get("sft_jsonl"):
                    train_rows = _read_jsonl(root / "export/sft_jsonl/train.jsonl")
                    val_rows = _read_jsonl(root / "export/sft_jsonl/val.jsonl")
                    report["exports"]["sft_jsonl"].update(num_train=len(train_rows), num_val=len(val_rows))
                    card_path = root / "export/sft_jsonl/dataset_card.json"
                    if card_path.is_file():
                        card = read_json(card_path)
                        card.update(num_train=len(train_rows), num_val=len(val_rows))
                        save_json(card_path, card)
                final_path = root / "final.jsonl"
                rows, digest = input_rows(final_path) if final_path.is_file() else ([], "")
                samples = [Sample.from_dict(row) for row in rows]
                report.update(dataset_sha256=digest, count=generated_count,
                              target=config.get("target"),
                              delivered=delivered,
                              target_met=summary["target_met"],
                              shortfall=summary["shortfall"],
                              stop_reason=stop_reason,
                              supply_exhausted=stop_reason == "supply_exhausted",
                              rounds=round_reports,
                              quality_profile=config.get("quality_profile"),
                              difficulties=dict(Counter(
                                  (s.get("labels", {}).get("estimated_difficulty") or {}).get("level", "unknown")
                                  for s in rows)),
                              measured_difficulties=dict(Counter(
                                  (s.get("labels", {}).get("difficulty") or {}).get("level", "unmeasured")
                                  for s in rows)),
                              routes=dict(Counter(
                                  (s.get("labels", {}).get("difficulty") or {}).get("policy", "unmeasured")
                                  for s in rows)),
                              evidence=dict(Counter(
                                  (s.get("labels", {}).get("evidence") or {}).get("status", "none")
                                  for s in rows)),
                              splits=dict(Counter(s.get("labels", {}).get("split", "unassigned") for s in rows)),
                              kinds=dict(Counter(s["kind"] for s in rows)),
                              languages=dict(Counter(language for s in rows for language in s["labels"].get("languages", []))),
                              skipped_commits=dict(commit_skips),
                              mutation_operators=dict(Counter(s["labels"]["mutation_operator"] for s in rows
                                                              if "mutation_operator" in s["labels"])),
                              generation_quality={"model": config.get("generator_model", {}).get("model")
                                                  if config.get("generator_model") else None,
                                                  "calls": dict(quality.calls) if quality else {},
                                                  "decisions": dict(quality.results) if quality else {}})
                report["stats"] = write_reports(root, samples, name=config["name"],
                                                config={"source": config["source"], "ref": config["ref"],
                                                        "strategies": config["strategies"],
                                                        "outputs": config["outputs"],
                                                        "quality_profile": config.get("quality_profile"),
                                                        "evidence": config.get("evidence"),
                                                        "screening": config.get("screening")},
                                                source_head=commit)
                runtime_missing = config.get("verify_harbor") and not shutil.which("docker")
                status = ("runtime_unavailable" if runtime_missing else
                          ("verified" if summary["verification"] == "docker-evidence" else "static-only")
                          if summary["num_tasks"] else "no_candidates")
                report["harbor_verification"] = {
                    "status": status,
                    "count": summary["num_tasks"],
                    "num_rl": summary["num_rl"],
                    "num_rl_eligible": summary.get("num_rl_eligible"),
                    "num_selected": summary["num_selected"],
                    "delivered": summary["delivered"],
                    "target": summary["target"],
                    "target_met": summary["target_met"],
                    "shortfall": summary["shortfall"],
                    "routes": summary["routes"],
                    "drop_reasons": summary["skipped"],
                }
                delivery = delivery_summary(config, report)
                if delivery:
                    report["delivery"] = delivery
                if records:
                    _write_harbor_zips(root, records, publish=config.get("publish_harbor", True),
                                       target=config.get("target"), delivered=delivered)
            else:
                source_id = config["input_id"]
                input_format = config.get("input_format", "jsonl")
                input_file = self.dataset_path(source_id, input_format) if source_id else Path(config["input_path"])
                if input_format == "harbor":
                    report = clean_harbor(root, input_file, config, progress)
                    report["input_id"] = source_id
                else:
                    report = clean_dataset(root, input_file, config, progress, managed=bool(source_id))
            if config["operation"] == "clean":
                harbor_exports = report["exports"].get("harbor_candidates", {})
                if harbor_exports.get("tasks"):
                    _write_harbor_zips(root, harbor_exports["tasks"], publish=True)
                cleaned = report["exports"].get("harbor_cleaned", {})
                if cleaned.get("num_tasks"):
                    directory = root / "export" / "harbor_cleaned"
                    archive_harbor_tasks(root / "harbor-cleaned.zip", directory,
                                         [task.name for task in directory.iterdir() if task.is_dir()])
            save_json(root / "report.json", report)
            artifacts = []
            for label, relative in ARTIFACTS.items():
                if label in ("train.jsonl", "val.jsonl") and "sft" in delivery and not delivery["sft"]["delivered"]:
                    continue
                path = root / relative
                if path.is_file():
                    size = path.stat().st_size
                    if size or label not in ("dropped.jsonl", "train.jsonl", "val.jsonl"):
                        artifacts.append({"name": label, "bytes": size})
            self.update(run_id, status="completed", report=report, artifacts=artifacts)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            self.update(run_id, status="failed", error=str(exc)[:500])
        except Exception:
            self.update(run_id, status="failed", error="处理引擎出错。请查看服务终端。")
            import traceback
            traceback.print_exc()


class Handler(BaseHTTPRequestHandler):
    def send_bytes(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, status=200):
        self.send_bytes(json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8", status)

    def local_request(self):
        host = self.headers.get("Host")
        port = self.server.server_port
        allowed = {f"localhost:{port}", f"127.0.0.1:{port}"}
        return host in allowed and self.headers.get("Origin") in (None, f"http://{host}")

    def do_POST(self):
        if not self.local_request() or self.headers.get_content_type() != "application/json":
            return self.json({"error": "仅接受工作台本地请求"}, 403)
        if self.path != "/api/runs":
            return self.json({"error": "找不到接口"}, 404)
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 8192:
                raise ValueError("请求长度无效")
            request = json.loads(self.rfile.read(size))
            if (isinstance(request, dict) and request.get("operation", "generate") == "generate"
                and request.get("generation_api") != GENERATION_API):
                return self.json({"error": "生成客户端版本过旧，请刷新页面或更新客户端后重新提交"}, 409)
            return self.json(self.server.runs.start(clean_request(request)), 201)
        except (ValueError, TypeError) as exc:
            return self.json({"error": str(exc)}, 400)

    def do_GET(self):
        if not self.local_request():
            return self.json({"error": "仅接受工作台本地请求"}, 403)
        assets = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                  "/style.css": ("style.css", "text/css")}
        if self.path in assets:
            name, media = assets[self.path]
            return self.send_bytes((ASSETS / name).read_bytes(), f"{media}; charset=utf-8")
        if self.path == "/api/runs":
            return self.json(self.server.runs.list())
        if self.path == "/api/capabilities":
            return self.json({"generation_api": GENERATION_API, "harbor_runtimes": ["python", "node-native"]})
        url = urlsplit(self.path)
        match = re.fullmatch(r"/api/runs/([a-f0-9]{32})(?:/(preview|files)/([\w.-]+))?", url.path)
        if match:
            run_id, action, name = match.groups()
            root = self.server.runs.root / run_id
            state = root / "run.json"
            if state.is_file():
                record = read_json(state)
                if action is None:
                    return self.json(describe_run(root, record))
                if record["status"] == "completed" and name in ARTIFACTS:
                    sft_delivery = (record.get("report") or {}).get("delivery", {}).get("sft")
                    if name in ("train.jsonl", "val.jsonl") and sft_delivery and not sft_delivery["delivered"]:
                        return self.json({"error": "本次 SFT 未达到交付数量"}, 404)
                    path = root / ARTIFACTS[name]
                    if path.is_file():
                        if action == "preview":
                            try:
                                if name.endswith(".jsonl"):
                                    with path.open(encoding="utf-8") as file:
                                        return self.json([json.loads(line) for line in itertools.islice(file, 10)])
                                if name.endswith(".json"):
                                    return self.json(read_json(path))
                                if name.endswith(".zip"):
                                    task = parse_qs(url.query, keep_blank_values=True).get("task", [None])[0]
                                    return self.json(preview_zip(path, task))
                            except KeyError:
                                return self.json({"error": "未找到该 Harbor 任务或其说明"}, 404)
                            except (OSError, ValueError, zipfile.BadZipFile):
                                return self.json({"error": "产物无法预览，请检查文件格式"}, 422)
                        if action == "files":
                            self.send_response(200)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                            self.send_header("Content-Length", str(path.stat().st_size))
                            self.end_headers()
                            with path.open("rb") as file:
                                shutil.copyfileobj(file, self.wfile)
                            return
        return self.json({"error": "找不到请求的内容"}, 404)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", type=Path, default=Path("workbench-runs"))
    args = parser.parse_args(argv)
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.runs = Runs(args.data_dir)
        print(f"Dataset Workbench · http://127.0.0.1:{server.server_port}", flush=True)
        with contextlib.suppress(KeyboardInterrupt):
            server.serve_forever()
        server.runs.executor.shutdown(cancel_futures=True)


if __name__ == "__main__":
    main()
