"""Package statically checked Harbor candidates without executing repository code."""
from __future__ import annotations

import io
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
from collections import Counter
from pathlib import Path, PurePosixPath

from datagen.core.base import Exporter
from datagen.core.registry import register
from datagen.exporters.harbor import REWARD_FILE, validate_task_dir
from datagen.exporters.node_runtime import NODE_EXTENSIONS, NODE_IMAGE, plan_node_snapshot
from datagen.generators.workbench import files as git_files, git_output, read_blob
from datagen.harbor_jobs import safe_parts, task_digest
from datagen.processors.basic import SECRET_PATTERNS

MAX_REPO_BYTES = 8 * 1024 * 1024


def task_instruction(sample):
    claims = []
    in_tests = False
    for line in sample.problem.splitlines():
        heading = re.match(r"^\s{0,3}#{1,6}\s+(.+)", line)
        if heading:
            in_tests = bool(re.match(r"tests?(?:\s|$)|testing\b|测试", heading[1], re.I))
        if in_tests or re.match(r"^\s*(?:tests? added|test plan|testing|测试计划)\s*[:：]", line, re.I):
            continue
        line = re.sub(r"https?://[^\s<>()]+/(?:pull|pulls|pull_requests|merge_requests|issues|commit|commits)/[^\s<>()]+", "", line)
        line = re.sub(r"\b(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s+#\d+|\(?#[0-9]+\)?|\b[a-f0-9]{7,40}\b", "", line, flags=re.I)
        claims.append(line)
    instruction = "\n".join(claims).strip()
    added_lines = [line[1:].strip() for line in sample.reference.splitlines()
                   if line.startswith("+") and not line.startswith("+++")]
    changed_tests = sample.labels.get("commit_evidence", {}).get("changed_test_symbols", {})
    test_names = {name.rsplit(".", 1)[-1] for names in changed_tests.values() for name in names}
    if (len(instruction) < 10 or re.search(r"(?m)^\s*(?:diff --git|@@\s)", instruction)
        or any(len(line) >= 18 and line in instruction for line in added_lines)
        or any(len(name) >= 7 and name in instruction for name in test_names)):
        raise ValueError("instruction_leak_or_missing_intent")
    return instruction


def write(path, text, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    if executable:
        path.chmod(0o755)


def materialize(sample, target):
    repo = sample.source["repo_path"]
    parent = sample.source.get("parent") or sample.source["commit"]
    tree = git_output(repo, "ls-tree", "-r", "-l", "-z", parent).strip("\0").split("\0")
    total = 0
    for item in tree:
        info = item.split("\t", 1)[0].split()
        if len(info) != 4 or info[0] not in ("100644", "100755"):
            raise ValueError("unsupported_snapshot_entry")
        total += int(info[3])
    if total > MAX_REPO_BYTES or len(tree) > 1000:
        raise ValueError("snapshot_too_large")
    archive = subprocess.run(["git", "-C", repo, "archive", parent],
                             capture_output=True, check=True, timeout=90,
                             env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar:
            parts = PurePosixPath(member.name).parts
            if not parts or any(part in ("..", "/", ".git") or "\\" in part or ":" in part
                                or part.endswith((".", " ")) or Path(part).is_reserved() for part in parts):
                raise ValueError("unsafe_snapshot_path")
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError("unsupported_snapshot_entry")
            data = tar.extractfile(member).read()
            text = data.decode("utf-8", "ignore")
            if any(pattern.search(text) for pattern in SECRET_PATTERNS.values()):
                raise ValueError("snapshot_contains_possible_secret")
            destination = target.joinpath(*parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as f:
                f.write(data)
            destination.chmod(member.mode & 0o777)


def node_task_plan(sample):
    paths = sample.labels["commit_evidence"]["changed_symbols"]
    if any(PurePosixPath(path).suffix not in NODE_EXTENSIONS for path in paths):
        raise ValueError("node_unsupported_import")
    base = sample.source.get("parent") or sample.source.get("historical_parent")
    if not base:
        raise ValueError("node_missing_dependency")
    snapshot, commit = sample.source["repo_path"], sample.source["commit"]
    selected = {path: sample.context["test_files_after"][path]
                for path in sample.labels["commit_evidence"]["changed_test_symbols"]}
    target, files, import_map = plan_node_snapshot(
        snapshot, commit, base, paths, selected, read_blob,
        lambda revision: set(git_files(snapshot, "ls-tree", "-r", "--name-only", "-z", revision)),
    )
    for rel in (*files, target):
        safe_parts(rel)
    # Preserve Node's package type without copying install scripts or registry settings.
    if git_output(snapshot, "ls-tree", base, "--", "package.json").strip():
        package = read_blob(snapshot, base, "package.json", 512_000)
        if package is None:
            raise ValueError("node_missing_dependency")
        manifest = json.loads(package)
        if not isinstance(manifest, dict):
            raise ValueError("node_invalid_package")
        package_type = manifest.get("type")
        if package_type in ("module", "commonjs"):
            files["package.json"] = json.dumps({"type": package_type})
    return files, {target: selected[target]}, import_map


def render(sample, task, runner):
    instruction = task_instruction(sample)
    repo_dir = task / "environment" / "repo"
    tests = sample.context["test_files_after"]
    node = sample.verifier.get("runtime") == "node-native"
    import_map = {}
    if node:
        files, tests, import_map = node_task_plan(sample)
        for rel, content in files.items():
            write(repo_dir.joinpath(*safe_parts(rel)), content)
        runner = "node-native"
    else:
        materialize(sample, repo_dir)
    if not node and sample.kind == "bug_fix":
        for rel, content in sample.context["buggy_files"].items():
            destination = repo_dir / rel
            if not destination.is_file() or not destination.resolve().is_relative_to(repo_dir):
                raise ValueError("unsafe_snapshot_path")
            write(destination, content)
    for rel in tests:
        target = (repo_dir / rel).resolve()
        if not target.is_relative_to(repo_dir):
            raise ValueError("unsafe_test_path")
        target.unlink(missing_ok=True)
    write(task / "instruction.md", instruction + "\n\nThe working directory is /workspace.\n")
    metadata = "javascript" if node else "python"
    write(task / "task.toml", f'''version = "1.0"

[metadata]
category = "software-engineering"
tags = ["{metadata}"]
verification = "static-only"

[verifier]
timeout_sec = 120.0

[agent]
timeout_sec = 300.0

[environment]
build_timeout_sec = 600.0
cpus = 2
allow_internet = false
''')
    install = "\nRUN pip install --no-cache-dir pytest==8.4.2" if runner == "pytest" else ""
    image = NODE_IMAGE if node else "python:3.11-slim"
    packages = "git python3" if node else "git"
    write(task / "environment" / "Dockerfile",
          f"FROM {image}\nRUN apt-get update && apt-get install -y --no-install-recommends {packages}"
          " && rm -rf /var/lib/apt/lists/*" + install + "\nWORKDIR /workspace\nCOPY repo/ .\n")
    for rel, content in tests.items():
        parts = PurePosixPath(rel).parts
        if any(part.endswith((".", " ")) or Path(part).is_reserved() for part in parts):
            raise ValueError("unsafe_test_path")
        write(task / "tests" / "files" / rel, content)
    required = list(tests) if node else [path for path in tests
                if PurePosixPath(path).name.startswith("test") or PurePosixPath(path).name.endswith("_test.py")]
    if not required:
        raise ValueError("no_target_test_module")
    write(task / "tests" / "verification.json", json.dumps({
        "evidence_version": 1, "runner": runner, "required_modules": sorted(required),
        **({"import_map": import_map} if node else {}),
    }))
    write(task / "tests" / "verify.py", Path(__file__).with_name("candidate_verifier.py").read_text("utf-8"))
    if node:
        write(task / "tests" / "node_test_observer.mjs", Path(__file__).with_name("node_test_observer.mjs").read_text("utf-8"))
    write(task / "tests" / "test.sh",
          f'#!/bin/bash\nset -eu\nrm -f {REWARD_FILE}\ncd /workspace\n'
          f'cp -r /tests/files/. .\nexec {"python3" if node else "python"} /tests/verify.py\n', executable=True)
    write(task / "solution" / "fix.patch", sample.reference)
    write(task / "solution" / "solve.sh", '#!/bin/bash\nset -eu\ncd /workspace\ngit apply /solution/fix.patch\n',
          executable=True)
    subprocess.run(["git", "apply", "--check", str(task / "solution" / "fix.patch")],
                   cwd=task / "environment" / "repo", capture_output=True, check=True, timeout=30,
                   env={**os.environ, "GIT_CEILING_DIRECTORIES": str(task / "environment")})
    if validate_task_dir(task):
        raise ValueError("invalid_task_structure")


@register("exporter", "harbor_candidates")
class HarborCandidates(Exporter):
    def __init__(self, ctx, runner):
        super().__init__(ctx)
        self.runner = runner

    def export(self, samples, out_dir):
        out_dir.mkdir(parents=True, exist_ok=True)
        tasks, skipped = [], Counter()
        seen = set()
        for sample in samples:
            languages = sample.labels.get("languages")
            node = (sample.verifier or {}).get("runtime") == "node-native"
            if languages and set(languages) != {"Python"} and not node:
                skipped["unsupported_runtime"] += 1
                continue
            if not sample.verifier or sample.kind not in ("code_edit", "bug_fix"):
                skipped["no_changed_python_test"] += 1
                continue
            identity = (sample.source.get("repo_url") or sample.source.get("repo_path"),
                        sample.source.get("parent") or sample.source["commit"],
                        hashlib.sha256((sample.reference or "").encode()).hexdigest())
            if identity in seen:
                skipped["duplicate_base_patch"] += 1
                continue
            prefix = "node" if node else "python"
            task = out_dir / f"{prefix}-{sample.source['commit'][:12]}-{sample.id[:8]}"
            try:
                render(sample, task.resolve(), self.runner)
            except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as error:
                reason = str(error) if isinstance(error, ValueError) else "package_or_patch_check_failed"
                skipped[reason] += 1
                if task.exists():
                    shutil.rmtree(task)
                continue
            seen.add(identity)
            tasks.append({"name": task.name, "sample_id": sample.id, "commit": sample.source["commit"],
                          "base_commit": identity[1], "patch_sha256": identity[2],
                          "content_sha256": task_digest(task), "guest_os": "linux", "runtime": prefix,
                          "verification": "static-only",
                          "difficulty": "unknown"})
        summary = {"num_tasks": len(tasks), "verification": "static-only", "tasks": tasks, "skipped": dict(skipped)}
        write(out_dir / "dataset_summary.json", json.dumps(summary, ensure_ascii=False, indent=2))
        return summary
