"""Harbor 任务目录导出与校验。

目录布局与 task.toml 字段请以所用 Harbor 版本的官方文档为准（https://www.harborframework.com/docs/tasks）。
版本差异集中在本文件的 TASK_TOML / render_task / REQUIRED 里适配，其余模块不感知 Harbor 细节。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from datagen.core.base import Exporter
from datagen.core.registry import register
from datagen.core.schema import Sample
from datagen.sandbox.workspace import base_commit

REWARD_FILE = "/logs/verifier/reward.txt"
REQUIRED = ["task.toml", "instruction.md", "environment/Dockerfile", "tests/test.sh", "solution/solve.sh"]

TASK_TOML = """version = "1.0"

[metadata]
category = "{category}"
difficulty = "{difficulty}"
tags = {tags}
source_repo = "{repo}"
source_commit = "{commit}"
generator = "{generator}"

[verifier]
timeout_sec = {verifier_timeout}

[agent]
timeout_sec = {agent_timeout}

[environment]
build_timeout_sec = {build_timeout}
cpus = {cpus}
memory_mb = {memory_mb}
"""

DOCKERFILE = """FROM {base_image}
RUN (command -v git >/dev/null || (apt-get update && apt-get install -y --no-install-recommends git)) \\
    && rm -rf /var/lib/apt/lists/*
WORKDIR /workspace
COPY repo/ /workspace/
{setup}
RUN git init -q && git add -A && git -c user.email=a@b -c user.name=datagen commit -qm base
"""

TEST_SH = """#!/bin/bash
# 判分脚本：测试文件在判分时才放入，对 Agent 不可见
mkdir -p "$(dirname {reward})"
cp -r /tests/files/. /workspace/ 2>/dev/null || true
cd /workspace
{test_cmd}
if [ $? -eq 0 ]; then echo 1 > {reward}; else echo 0 > {reward}; fi
"""

SOLVE_SH = """#!/bin/bash
cd /workspace
git apply --unidiff-zero <<'DATAGEN_PATCH'
{patch}
DATAGEN_PATCH
"""


def task_name(s: Sample) -> str:
    repo = re.sub(r"[^a-zA-Z0-9-]+", "-", str(s.source.get("repo", "repo"))).strip("-").lower()
    return f"{repo}-{s.kind.replace('_', '-')}-{s.id[:8]}"


def render_task(s: Sample, d: Path, base_image: str = "python:3.11-slim", setup_cmd: str | None = None,
                materialize_repo: bool = False, agent_timeout: int = 1800, verifier_timeout: int = 600) -> Path:
    for sub in ("environment/repo", "tests/files", "solution"):
        (d / sub).mkdir(parents=True, exist_ok=True)

    (d / "instruction.md").write_text(s.problem.strip() + "\n", "utf-8")
    (d / "task.toml").write_text(TASK_TOML.format(
        category="software-engineering", difficulty=s.labels.get("difficulty", "unknown"),
        tags=json.dumps([s.kind, s.source.get("generator", "")]), repo=s.source.get("repo", ""),
        commit=s.source.get("commit", ""), generator=s.source.get("generator", ""),
        verifier_timeout=verifier_timeout, agent_timeout=agent_timeout,
        build_timeout=900, cpus=2, memory_mb=4096), "utf-8")
    (d / "environment/Dockerfile").write_text(DOCKERFILE.format(
        base_image=base_image, setup=f"RUN {setup_cmd}" if setup_cmd else ""), "utf-8")

    if materialize_repo:
        archive = subprocess.run(["git", "-C", s.source["repo_path"], "archive", base_commit(s)],
                                 check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(d / "environment/repo")], input=archive, check=True)
        for rel, content in s.context.get("buggy_files", {}).items():
            (d / "environment/repo" / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / "environment/repo" / rel).write_text(content, "utf-8")

    for rel, content in s.context.get("test_files_after", {}).items():
        (d / "tests/files" / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / "tests/files" / rel).write_text(content, "utf-8")

    test_cmd = (s.verifier or {}).get("test_cmd") or "# MISSING_TEST_CMD\nexit 1"
    (d / "tests/test.sh").write_text(TEST_SH.format(reward=REWARD_FILE, test_cmd=test_cmd), "utf-8")
    (d / "solution/solve.sh").write_text(SOLVE_SH.format(patch=(s.reference or "").rstrip("\n")), "utf-8")
    for sh in ("tests/test.sh", "solution/solve.sh"):
        os.chmod(d / sh, 0o755)
    return d


def validate_task_dir(d: Path) -> list[str]:
    errors = [f"缺少文件 {f}" for f in REQUIRED if not (d / f).exists()]
    if errors:
        return errors
    try:
        tomllib.loads((d / "task.toml").read_text("utf-8"))
    except tomllib.TOMLDecodeError as e:
        errors.append(f"task.toml 解析失败: {e}")
    if not (d / "instruction.md").read_text("utf-8").strip():
        errors.append("instruction.md 为空")
    test_sh = (d / "tests/test.sh").read_text("utf-8")
    if REWARD_FILE not in test_sh:
        errors.append("test.sh 未写出 reward")
    if "MISSING_TEST_CMD" in test_sh:
        errors.append("test.sh 缺少测试命令")
    for sh in ("tests/test.sh", "solution/solve.sh"):
        if not os.access(d / sh, os.X_OK):
            errors.append(f"{sh} 不可执行")
    if "DATAGEN_PATCH\n\nDATAGEN_PATCH" in (d / "solution/solve.sh").read_text("utf-8"):
        errors.append("参考解答为空")
    return errors


@register("exporter", "harbor")
class HarborExporter(Exporter):
    def __init__(self, ctx, base_image: str = "python:3.11-slim", setup_cmd: str | None = None,
                 materialize_repo: bool = True):
        super().__init__(ctx)
        self.base_image, self.setup_cmd, self.materialize_repo = base_image, setup_cmd, materialize_repo

    def export(self, samples: list[Sample], out_dir: Path) -> dict[str, Any]:
        ok, bad = 0, {}
        for s in samples:
            d = render_task(s, out_dir / task_name(s), self.base_image, self.setup_cmd, self.materialize_repo)
            errs = validate_task_dir(d)
            if errs:
                bad[d.name] = errs
            else:
                ok += 1
        summary = {"num_tasks": ok, "invalid": bad}
        (out_dir / "dataset_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), "utf-8")
        return summary
