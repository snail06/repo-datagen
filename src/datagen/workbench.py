"""Loopback-only dataset workbench."""
from __future__ import annotations

import argparse
import contextlib
import itertools
import json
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
ID = re.compile(r"[a-f0-9]{32}")
ARTIFACTS = {
    "generated.jsonl": "generated.jsonl",
    "final.jsonl": "final.jsonl",
    "cleaned.jsonl": "cleaned.jsonl",
    "train.jsonl": "export/sft_jsonl/train.jsonl",
    "val.jsonl": "export/sft_jsonl/val.jsonl",
    "dataset_card.json": "export/sft_jsonl/dataset_card.json",
    "harbor-candidates.zip": "harbor-candidates.zip",
    "harbor-rl-train.zip": "harbor-rl-train.zip",
    "harbor-cleaned.zip": "harbor-cleaned.zip",
    "harbor-summary.json": "export/harbor_cleaned/dataset_summary.json",
    "report.json": "report.json",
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


def evidence_config(data, outputs):
    mode = data.get("evidence_mode")
    if mode is None:
        mode = "docker" if "harbor" in outputs and shutil.which("docker") else "static"
    if mode not in ("off", "static", "docker"):
        raise ValueError("证据校验模式必须是 off、static 或 docker")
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


def screening_config(data, outputs, generator_model):
    enabled = data.get("screen_difficulty") is True and "harbor" in outputs
    if enabled and not generator_model:
        raise ValueError("启用难度筛查需要填写生成模型（用于求解器）")
    k = data.get("screen_k", 3)
    if type(k) is not int or not 1 <= k <= 10:
        raise ValueError("难度采样次数须为 1 至 10")
    if enabled and k < 3:
        raise ValueError("难度筛查至少需要 3 次有效试验")
    maximum = data.get("screen_max_tasks", 50)
    if type(maximum) is not int or not 1 <= maximum <= 200:
        raise ValueError("难度筛查任务上限须为 1 至 200")
    return {"enabled": enabled, "k": k, "solver": "llm_patch", "llm": "solver",
            "temperature": 0.2, "min_valid": k, "max_tasks": maximum,
            "thresholds": {"hard": 0.25, "medium": 0.75},
            "policy": {"unsolved": "reserve", "trivial": "sft_only"}}


def selection_config(data):
    target = data.get("target_count", data.get("selection_target"))
    if target is not None and (type(target) is not int or not 1 <= target <= 200):
        raise ValueError("最终交付数量须为 1 至 200")
    module_max = data.get("module_max", target or 2)
    if type(module_max) is not int or not 1 <= module_max <= 200:
        raise ValueError("单模块上限须为 1 至 200")
    return {"target": target, "module_max": module_max, "operator_max": 5}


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
    limit = data.get("limit", 30)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("处理上限须为 1 至 200")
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
    if generator_model:
        generator_model["sdk_max_retries"] = 0
    model_budget = data.get("model_budget", 20)
    if type(model_budget) is not int or not 1 <= model_budget <= 100:
        raise ValueError("每条生成路线的模型调用上限须为 1 至 100")
    outputs = list(dict.fromkeys(outputs))
    evidence = evidence_config(data, outputs)
    screening = screening_config(data, outputs, generator_model)
    if screening["enabled"] and evidence["mode"] != "docker":
        raise ValueError("难度筛查需要开启 Docker 证据校验")
    selection = selection_config(data)
    if selection["target"] is not None and "harbor" in outputs:
        if evidence["mode"] != "docker" or not screening["enabled"]:
            raise ValueError("正式 Harbor 交付需要开启 Docker 证据校验和模型难度筛查")
        if not shutil.which("docker"):
            raise ValueError("当前缺少 Docker，无法验收正式 Harbor 训练集")
        screening["max_tasks"] = max(screening["max_tasks"], min(200, selection["target"] * 4))
    return dict(operation="generate", name=name.strip(), source=source, location=location if source != "demo" else "",
                ref=ref if source != "demo" else "HEAD", limit=limit, strategies=list(dict.fromkeys(strategies)),
                difficulty=difficulty, runner=runner, generator_model=generator_model, model_budget=model_budget,
                extra_extensions=extra_extensions, outputs=outputs,
                evidence=evidence, screening=screening, selection=selection,
                verify_harbor=evidence["mode"] == "docker" and "harbor" in outputs)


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
    harbor_only = outputs == ["harbor"]
    target = config.get("selection", {}).get("target")
    tuning = {"limit": min(200, max(config["limit"], target * 4)) if target else config["limit"],
              "difficulty": config["difficulty"],
              "model_budget": config.get("model_budget", 20)}
    generators.append({"type": "workbench_commits", **tuning,
                       "test_cmd": test_command(config["runner"]),
                       "defer_model": True,
                       "harbor_only": harbor_only,
                       "require_fix": harbor_only,
                       "max_per_module": max(3, target or 0),
                       "extra_extensions": config.get("extra_extensions", []),
                       "include_reversions": mutations, "include_commits": history})
    if mutations:
        generators.append({"type": "workbench_mutations", **tuning, "defer_model": True,
                           "test_cmd": test_command(config["runner"]),
                           "max_per_file": 1, "exclude_external": True,
                           "min_related_tests": 1})
    repo = {"path": str(path), "ref": commit, "name": "pricing-demo" if config["source"] == "demo" else path.name}
    if config["source"] == "remote":
        repo["url"] = config["location"]
    exporters = []
    if "harbor" in outputs:
        exporters.append(dict(type="harbor_candidates", runner=config["runner"],
                              evidence=config.get("evidence", {"mode": "static"}),
                              screening=config.get("screening", {}),
                              selection=config.get("selection", {}),
                              install=config.get("evidence", {}).get("install", "auto")))
    if "sft" in outputs:
        exporters.append(dict(type="sft_jsonl", include_meta=target is None, reasoning="drop",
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


def delivery_summary(config, report):
    target = config.get("selection", {}).get("target")
    if config["operation"] != "generate" or target is None:
        return {}
    counts = {"sft": report["exports"].get("sft_jsonl", {}).get("num_train", 0),
              "harbor": report["exports"].get("harbor_candidates", {}).get("num_rl", 0)}
    return {kind: {"target": target, "qualified": counts[kind],
                   "delivered": target if counts[kind] == target else 0,
                   "shortfall": max(0, target - counts[kind])}
            for kind in config["outputs"]}


def archive_harbor_tasks(output, directory, task_names):
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(task_names):
            task = directory / name
            for item in sorted(task.rglob("*")):
                if item.is_file():
                    archive.write(item, item.relative_to(directory).as_posix())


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
            paths = (("harbor-cleaned.zip", "harbor-candidates.zip") if input_format == "harbor" else
                     ("generated.jsonl", "cleaned.jsonl", "checkpoints/00_generate.jsonl"))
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
                pipeline = Pipeline(generation_config(root, config, path, commit))
                report = pipeline.run(on_progress=progress)
                quality = pipeline.stages[0][1]
                raw = root / "generated.jsonl"
                (root / "checkpoints" / "00_generate.jsonl").replace(raw)
                rows, digest = input_rows(raw)
                generated_count = len(rows)
                final = root / "final.jsonl"
                if final.is_file():
                    rows, _ = input_rows(final)
                samples = [Sample.from_dict(row) for row in rows]
                report.update(dataset_sha256=digest, count=generated_count,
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
                              skipped_commits=dict(pipeline.generators[0].skipped_commits),
                              mutation_operators=dict(Counter(s["labels"]["mutation_operator"] for s in rows
                                                              if "mutation_operator" in s["labels"])),
                              generation_quality={"model": config.get("generator_model", {}).get("model")
                                                  if config.get("generator_model") else None,
                                                  "calls": dict(quality.calls), "decisions": dict(quality.results)})
                report["stats"] = write_reports(root, samples, name=config["name"],
                                                config={"source": config["source"], "ref": config["ref"],
                                                        "strategies": config["strategies"],
                                                        "outputs": config["outputs"],
                                                        "evidence": config.get("evidence"),
                                                        "screening": config.get("screening")},
                                                source_head=commit)
                harbor = report["exports"].get("harbor_candidates", {})
                if harbor:
                    runtime_missing = config.get("verify_harbor") and not shutil.which("docker")
                    report["harbor_verification"] = {
                        "status": "runtime_unavailable" if runtime_missing else
                                  ("verified" if harbor.get("verification") == "docker-evidence"
                                   else "static-only") if harbor.get("num_tasks") else "no_candidates",
                        "count": harbor.get("num_tasks", 0),
                        "num_rl": harbor.get("num_rl", 0),
                        "routes": harbor.get("routes", {}),
                        "drop_reasons": harbor.get("skipped", {}),
                    }
            else:
                source_id = config["input_id"]
                input_format = config.get("input_format", "jsonl")
                input_file = self.dataset_path(source_id, input_format) if source_id else Path(config["input_path"])
                if input_format == "harbor":
                    report = clean_harbor(root, input_file, config, progress)
                    report["input_id"] = source_id
                else:
                    report = clean_dataset(root, input_file, config, progress, managed=bool(source_id))
            for key, archive_name in (("harbor_candidates", "harbor-candidates.zip"), ("harbor_cleaned", "harbor-cleaned.zip")):
                if report["exports"].get(key, {}).get("num_tasks"):
                    harbor = root / "export" / key
                    archive_harbor_tasks(root / archive_name, harbor,
                                         [task.name for task in harbor.iterdir() if task.is_dir()])
            harbor_report = report["exports"].get("harbor_candidates", {})
            delivery = delivery_summary(config, report)
            if delivery:
                report["delivery"] = delivery
            admitted = [task for task in harbor_report.get("tasks", []) if task.get("rl_training")]
            if admitted and ("harbor" not in delivery or delivery["harbor"]["delivered"]):
                harbor = root / "export" / "harbor_candidates"
                archive_harbor_tasks(root / "harbor-rl-train.zip", harbor, [task["name"] for task in admitted])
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
            return self.json(self.server.runs.start(clean_request(json.loads(self.rfile.read(size)))), 201)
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
            return self.json({"generation_api": 2, "harbor_runtimes": ["python", "node-native"]})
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
