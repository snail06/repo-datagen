"""Package checked Harbor candidates and, when enabled, attach measured evidence."""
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
from datagen.evidence.classify import dependency_install, is_test_module
from datagen.evidence.gate import EvidenceGate
from datagen.evidence.trial import DockerTrialRunner
from datagen.exporters.harbor import REWARD_FILE, validate_task_dir
from datagen.exporters.node_runtime import NODE_EXTENSIONS, NODE_IMAGE, plan_node_snapshot
from datagen.generators.workbench import files as git_files, git_output, read_blob
from datagen.harbor_jobs import safe_parts, task_digest
from datagen.processors.basic import SECRET_PATTERNS
from datagen.quality.instruction import assess_instruction
from datagen.screening.screen import DifficultyScreen
from datagen.screening.solvers import CommandSolver, LLMPatchSolver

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
    added_lines = [line[1:].strip() for line in (sample.reference or "").splitlines()
                   if line.startswith("+") and not line.startswith("+++")]
    changed_tests = (sample.labels or {}).get("commit_evidence", {}).get("changed_test_symbols", {})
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


def materialize(sample, target, max_repo_bytes=MAX_REPO_BYTES):
    repo = sample.source.get("repo_path")
    if not repo:
        raise ValueError("missing_repo_path")
    parent = sample.source.get("parent") or sample.source.get("commit")
    if not parent:
        raise ValueError("missing_base_commit")
    tree = git_output(repo, "ls-tree", "-r", "-l", "-z", parent).strip("\0").split("\0")
    total = 0
    for item in tree:
        info = item.split("\t", 1)[0].split()
        if len(info) != 4 or info[0] not in ("100644", "100755"):
            raise ValueError("unsupported_snapshot_entry")
        total += int(info[3])
    if total > max_repo_bytes or len(tree) > 1000:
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
    evidence = (sample.labels or {}).get("commit_evidence") or {}
    paths = evidence.get("changed_symbols")
    changed_tests = evidence.get("changed_test_symbols")
    if not isinstance(paths, dict) or not isinstance(changed_tests, dict):
        raise ValueError("node_missing_evidence")
    if any(PurePosixPath(path).suffix not in NODE_EXTENSIONS for path in paths):
        raise ValueError("node_unsupported_import")
    base = sample.source.get("parent") or sample.source.get("historical_parent")
    if not base:
        raise ValueError("node_missing_dependency")
    snapshot = sample.source.get("repo_path")
    commit = sample.source.get("commit")
    if not snapshot or not commit:
        raise ValueError("node_missing_evidence")
    test_files = sample.context.get("test_files_after") or {}
    selected = {path: test_files[path] for path in changed_tests if path in test_files}
    if not selected:
        raise ValueError("node_missing_test_files")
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
    # tsx uses tsconfig paths (@/*) and TypeScript resolution at runtime.
    for config in ("tsconfig.json", "server/tsconfig.json", "tsconfig.base.json"):
        if git_output(snapshot, "ls-tree", base, "--", config).strip():
            content = read_blob(snapshot, base, config, 100_000)
            if content:
                files[config] = content
    return files, {target: selected[target]}, import_map


def _toml(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return json.dumps(str(value), ensure_ascii=False)


def _module(sample) -> str:
    for key in ("files", "buggy_files"):
        paths = list((sample.context.get(key) or {}).keys())
        if paths:
            parts = paths[0].split("/")
            return "/".join(parts[:2]) if len(parts) > 1 else parts[0]
    return "unknown"


def write_task_toml(task: Path, sample, *, verification: str = "static-only") -> None:
    measured = (sample.labels or {}).get("difficulty") or {}
    evidence = (sample.labels or {}).get("evidence") or {}
    static = (sample.labels or {}).get("estimated_difficulty") or {}
    difficulty = measured.get("level") or static.get("level") or "unknown"
    split = (sample.labels or {}).get("split") or "train"
    tags = [sample.kind, (sample.source or {}).get("generator", "")]
    lines = [
        'schema_version = "1.4"', "", "[metadata]",
        'category = "software-engineering"',
        f"tags = {json.dumps(tags, ensure_ascii=False)}",
        f"difficulty = {_toml(difficulty)}",
        f"verification = {_toml(verification)}",
        f"split = {_toml(split)}",
        f"module = {_toml(_module(sample))}",
        f"source_repo = {_toml((sample.source or {}).get('repo', ''))}",
        f"source_commit = {_toml((sample.source or {}).get('commit', ''))}",
        f"generator = {_toml((sample.source or {}).get('generator', ''))}",
    ]
    if measured:
        for key in ("pass_rate", "passes", "k", "valid", "ci_low", "ci_high"):
            if measured.get(key) is not None:
                lines.append(f"{key if key != 'k' else 'pass_rate_k'} = {_toml(measured[key])}")
        if measured.get("model") is not None:
            lines.append(f"eval_model = {_toml(measured['model'])}")
        lines.append(f"eval_harness = {_toml(measured.get('solver', ''))}")
    if evidence.get("f2p"):
        lines.append(f"fail_to_pass = {json.dumps(evidence['f2p'], ensure_ascii=False)}")
    if evidence.get("p2p"):
        lines.append(f"pass_to_pass = {json.dumps(evidence['p2p'], ensure_ascii=False)}")
    lines += ["", "[verifier]", "timeout_sec = 120.0", "", "[agent]", "timeout_sec = 300.0", "", "[environment]",
              "build_timeout_sec = 600.0", "cpus = 2", 'network_mode = "no-network"', ""]
    write(task / "task.toml", "\n".join(lines))


def render(sample, task, runner, *, install="auto", base_image=None, verifier_timeout=120,
           max_repo_bytes=MAX_REPO_BYTES):
    instruction = task_instruction(sample)
    repo_dir = task / "environment" / "repo"
    tests = sample.context.get("test_files_after") or {}
    if not tests:
        raise ValueError("missing_test_files")
    node = (sample.verifier or {}).get("runtime") == "node-native"
    import_map = {}
    if node:
        files, tests, import_map = node_task_plan(sample)
        for rel, content in files.items():
            write(repo_dir.joinpath(*safe_parts(rel)), content)
        runner = "node-native"
    else:
        materialize(sample, repo_dir, max_repo_bytes)
    if not node and sample.kind == "bug_fix":
        buggy = sample.context.get("buggy_files") or {}
        if not buggy:
            raise ValueError("missing_buggy_files")
        for rel, content in buggy.items():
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
    write_task_toml(task, sample)
    install_cmd = None if node else dependency_install(repo_dir, install)
    install_run = f"\nRUN {install_cmd}" if install_cmd else ""
    if runner == "pytest":
        install_run += "\nRUN pip install --no-cache-dir pytest==8.4.2"
    image = NODE_IMAGE if node else (base_image or "python:3.11")
    packages = "git python3" if node else "git"
    node_deps = ("\nRUN if [ -d /opt/deps/node_modules ]; then "
                 "ln -sfn /opt/deps/node_modules /workspace/node_modules; fi") if node else ""
    write(task / "environment" / "Dockerfile",
          f"FROM {image}\nRUN if ! command -v git >/dev/null 2>&1"
          + (" || ! command -v python3 >/dev/null 2>&1" if node else "")
          + f"; then apt-get update && apt-get install -y --no-install-recommends {packages}"
          " && rm -rf /var/lib/apt/lists/*; fi" + install_run
          + "\nWORKDIR /workspace\nCOPY repo/ .\n" + node_deps + "\n")
    for rel, content in tests.items():
        parts = PurePosixPath(rel).parts
        if any(part.endswith((".", " ")) or Path(part).is_reserved() for part in parts):
            raise ValueError("unsafe_test_path")
        write(task / "tests" / "files" / rel, content)
    required = list(tests) if node else [path for path in tests if is_test_module(path)]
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
    write(task / "solution" / "fix.patch", sample.reference or "")
    write(task / "solution" / "solve.sh",
          '#!/bin/bash\nset -eu\ncd /workspace\ngit apply --unidiff-zero /solution/fix.patch\n',
          executable=True)
    subprocess.run(["git", "apply", "--unidiff-zero", "--check", str(task / "solution" / "fix.patch")],
                   cwd=task / "environment" / "repo", capture_output=True, check=True, timeout=30,
                   env={**os.environ, "GIT_CEILING_DIRECTORIES": str(task / "environment")})
    if validate_task_dir(task):
        raise ValueError("invalid_task_structure")


def _selection_priority(record):
    route = record.get("route", "keep")
    order = {"rl": 0, "keep": 1, "unmeasured": 1, "sft_only": 2, "reserve": 3}
    difficulty = record.get("difficulty")
    diff_order = {"medium": 0, "hard": 1, "easy": 2, "unsolved": 3, "trivial": 4}.get(difficulty, 5)
    return order.get(route, 4), record.get("split") == "eval", diff_order, record["name"]


def select_tasks(records, config):
    """Mark records selected/rejected under route, source, module and operator quotas."""
    if not config:
        for record in records:
            record.setdefault("selected", True)
        return records
    target = config.get("target")
    module_max = config.get("module_max", 2)
    operator_max = config.get("operator_max", 5)
    allowed = set(config.get("allowed_routes") or ())
    module_counts: Counter[str] = Counter()
    operator_counts: Counter[str] = Counter()
    selected = 0
    for record in sorted(records, key=_selection_priority):
        route = record.get("route", "unmeasured")
        if allowed and route not in allowed:
            record["selected"] = False
            record["selection_reason"] = "route_not_deliverable"
            continue
        if target is not None and selected >= int(target):
            record["selected"] = False
            record["selection_reason"] = "target_reached"
            continue
        module = record.get("module", "unknown")
        operator = record.get("operator") or ""
        if module_counts[module] >= module_max:
            record["selected"] = False
            record["selection_reason"] = "module_quota"
            continue
        if operator and operator_counts[operator] >= operator_max:
            record["selected"] = False
            record["selection_reason"] = "operator_quota"
            continue
        record["selected"] = True
        record.pop("selection_reason", None)
        selected += 1
        module_counts[module] += 1
        if operator:
            operator_counts[operator] += 1
    return records


def describe_rl_exclusions(tasks):
    exclusions = Counter()
    for row in tasks:
        if row.get("rl_training"):
            row.pop("rl_exclusion_reason", None)
            continue
        evidence = row.get("evidence") or {}
        if row.get("verification") != "docker-evidence":
            reason = "static_only"
        elif row.get("route") in ("keep", "unmeasured", None):
            reason = row.get("difficulty_reason") or "difficulty_not_measured"
        elif row["route"] != "rl":
            reason = "model_route:" + row["route"]
        elif (row.get("valid_difficulty_trials") or 0) < 3 or row["valid_difficulty_trials"] != row.get("pass_rate_k"):
            reason = "insufficient_trials"
        elif not row.get("f2p") or not row.get("p2p"):
            reason = "missing_test_evidence"
        elif len(evidence.get("nop") or []) < 2 or len(evidence.get("oracle") or []) < 2:
            reason = "insufficient_controls"
        elif (row.get("instruction_quality") or {}).get("status") != "pass":
            reason = "instruction_quality"
        elif row.get("split") != "train":
            reason = "validation_split"
        else:
            reason = row.get("selection_reason") or "selection_quota"
        row["rl_exclusion_reason"] = reason
        exclusions[reason] += 1
    return dict(exclusions)


@register("exporter", "harbor_candidates")
class HarborCandidates(Exporter):
    def __init__(self, ctx, runner, evidence=None, screening=None, selection=None,
                 install="auto", min_instruction_chars=40, require_expected_behavior=False,
                 max_repo_bytes=MAX_REPO_BYTES, publish=True):
        super().__init__(ctx)
        self.runner = runner
        self.evidence_config = evidence or {"mode": "static"}
        self.screening_config = screening or {}
        self.selection_config = selection or {}
        self.install = install
        self.publish = publish
        self.min_instruction_chars = min_instruction_chars
        self.require_expected_behavior = require_expected_behavior
        self.max_repo_bytes = max_repo_bytes
        self.gate = None
        if self.evidence_config.get("mode") == "docker":
            trial_runner = self.evidence_config.get("runner") or DockerTrialRunner()
            self.gate = EvidenceGate(
                trial_runner,
                trials=self.evidence_config.get("trials", 2),
                timeout=self.evidence_config.get("timeout", 600),
                canaries=self.evidence_config.get("canaries", True),
                require_p2p=self.evidence_config.get("require_p2p", True),
                allow_external=self.evidence_config.get("allow_external", False),
                min_valid=self.evidence_config.get("min_valid", 2),
                partial_canary=self.evidence_config.get("partial_canary", True),
                noise_canary=self.evidence_config.get("noise_canary", True),
            )
        self.screen = None
        if self.screening_config.get("enabled"):
            solver = self._build_solver(self.screening_config)
            if solver is not None:
                self.screen = DifficultyScreen(
                    solver,
                    runner=self.evidence_config.get("runner") or DockerTrialRunner(),
                    k=self.screening_config.get("k", 3),
                    min_valid=self.screening_config.get("min_valid", 1),
                    max_tasks=self.screening_config.get("max_tasks", 50),
                    timeout=self.screening_config.get("timeout", 600),
                    thresholds=self.screening_config.get("thresholds"),
                    policy=self.screening_config.get("policy"),
                )

    def _build_solver(self, config):
        kind = config.get("solver", "llm_patch")
        if kind == "command":
            template = config.get("command")
            return CommandSolver(template, timeout=config.get("timeout", 1800)) if template else None
        llm_name = config.get("llm", "solver")
        if llm_name not in self.ctx.llm_specs:
            return None
        return LLMPatchSolver(self.ctx, llm_name=llm_name,
                              temperature=config.get("temperature", 0.2))

    def _skip(self, sample, reason, skipped):
        skipped[reason] += 1
        if self.evidence_config.get("mode") == "docker":
            # Strict/standard validation is a delivery gate, not just a report row.
            sample.drop(f"harbor:{reason}")

    def export(self, samples, out_dir):
        out_dir.mkdir(parents=True, exist_ok=True)
        tasks, skipped = [], Counter()
        seen = set()
        for sample in samples:
            languages = sample.labels.get("languages")
            node = (sample.verifier or {}).get("runtime") == "node-native"
            if languages and set(languages) != {"Python"} and not node:
                self._skip(sample, "unsupported_runtime", skipped)
                continue
            if not sample.verifier or sample.kind not in ("code_edit", "bug_fix"):
                self._skip(sample, "no_changed_python_test", skipped)
                continue
            commit = sample.source.get("commit")
            if not commit:
                self._skip(sample, "no_source_commit", skipped)
                continue
            if not sample.source.get("repo_path"):
                self._skip(sample, "no_repo_snapshot", skipped)
                continue
            identity = (sample.source.get("repo_url") or sample.source.get("repo_path"),
                        sample.source.get("parent") or commit,
                        hashlib.sha256((sample.reference or "").encode()).hexdigest())
            if identity in seen:
                self._skip(sample, "duplicate_base_patch", skipped)
                continue
            problems = assess_instruction(sample.problem, sample,
                                          min_chars=self.min_instruction_chars,
                                          require_expected=self.require_expected_behavior)
            hard = [item for item in problems
                    if item.startswith(("instruction_contains_diff", "instruction_contains_commit_hash"))]
            if self.require_expected_behavior:
                hard += [item for item in problems if item == "instruction_missing_expected_behavior"]
            if hard:
                self._skip(sample, "instruction:" + hard[0].split(":", 1)[0], skipped)
                continue
            sample.labels["instruction_quality"] = {
                "status": "pass" if not problems else "review",
                "errors": problems,
            }
            prefix = "node" if node else "python"
            task = out_dir / f"{prefix}-{commit[:12]}-{sample.id[:8]}"
            image = None
            try:
                render(sample, task.resolve(), self.runner, install=self.install,
                       max_repo_bytes=self.max_repo_bytes)
                if self.gate is not None:
                    result = self.gate.run(task, sample)
                    image = result.image
                    if not result.verified:
                        self._skip(sample, result.reason or "evidence_failed", skipped)
                        shutil.rmtree(task, ignore_errors=True)
                        continue
                if self.screen is not None:
                    self.screen.run(task, sample, image=image)
                write_task_toml(task, sample,
                                verification="docker-evidence" if self.gate is not None
                                and (sample.labels.get("evidence") or {}).get("status") == "verified"
                                else "static-only")
            except (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError) as error:
                reason = str(error) if isinstance(error, ValueError) else "package_or_patch_check_failed"
                self._skip(sample, reason, skipped)
                shutil.rmtree(task, ignore_errors=True)
                continue
            seen.add(identity)
            measured = sample.labels.get("difficulty") or {}
            evidence = sample.labels.get("evidence") or {}
            tasks.append({"name": task.name, "sample_id": sample.id, "commit": commit,
                          "base_commit": identity[1], "patch_sha256": identity[2],
                          "content_sha256": task_digest(task), "guest_os": "linux", "runtime": prefix,
                          "verification": "docker-evidence" if evidence.get("status") == "verified"
                          else "static-only",
                          "estimated_difficulty": (sample.labels.get("estimated_difficulty") or {}).get("level", "unknown"),
                          "measured_difficulty": measured.get("level", "unmeasured"),
                          "difficulty": measured.get("level") or
                          (sample.labels.get("estimated_difficulty") or {}).get("level", "unknown"),
                          "pass_rate": measured.get("pass_rate"),
                          "pass_rate_k": measured.get("k"),
                          "valid_difficulty_trials": measured.get("valid"),
                          "difficulty_reason": measured.get("reason"),
                          "ci_low": measured.get("ci_low"),
                          "ci_high": measured.get("ci_high"),
                          "eval_model": measured.get("model"),
                          "eval_harness": measured.get("solver"),
                          "route": measured.get("policy", "unmeasured"),
                          "module": _module(sample),
                          "operator": sample.labels.get("mutation_operator"),
                          "split": sample.labels.get("split"),
                          "instruction_quality": sample.labels.get("instruction_quality") or {},
                          "f2p": evidence.get("f2p", []), "p2p": evidence.get("p2p", []),
                          "evidence": {"nop": evidence.get("nop"), "oracle": evidence.get("oracle"),
                                       "canaries": evidence.get("canaries")}})
        eligible = []
        for row in tasks:
            row["rl_eligible"] = bool(
                row.get("split") == "train"
                and row.get("route") == "rl" and row.get("verification") == "docker-evidence"
                and (row.get("valid_difficulty_trials") or 0) >= 3
                and row["valid_difficulty_trials"] == row.get("pass_rate_k")
                and (row.get("instruction_quality") or {}).get("status") == "pass"
                and len(row["evidence"]["nop"] or []) >= 2
                and len(row["evidence"]["oracle"] or []) >= 2
                and bool(row.get("f2p")) and bool(row.get("p2p")))
            row["rl_training"] = False
            if row["rl_eligible"]:
                eligible.append(row)
        target = self.selection_config.get("target")
        strict_rl = self.selection_config.get("rl_eligible_only") is True
        if target is None and not strict_rl:
            select_tasks(tasks, self.selection_config)
        else:
            # Formal delivery: only verified, difficulty-tested train-split RL tasks count.
            for row in tasks:
                row["selected"] = False
                row["selection_reason"] = "not_rl_eligible"
            select_tasks(eligible, self.selection_config)
        for row in eligible:
            row["rl_training"] = bool(row.get("selected", False))
            if row["rl_training"]:
                row.pop("selection_reason", None)
        selected = [row for row in tasks if row.get("selected", True)]
        summary = {
            "num_tasks": len(tasks),
            "num_rl": sum(1 for row in selected if row.get("rl_training")),
            "num_rl_eligible": len(eligible),
            "num_selected": len(selected),
            "delivered": len(selected),
            "target": target,
            "target_met": None if target is None else len(selected) >= target,
            "shortfall": None if target is None else max(0, target - len(selected)),
            "publish": self.publish,
            "rl_exclusions": describe_rl_exclusions(tasks),
            "verification": "docker-evidence" if self.gate is not None else "static-only",
            "tasks": tasks,
            "skipped": dict(skipped),
            "difficulty": dict(Counter(row["difficulty"] for row in tasks)),
            "routes": dict(Counter(row.get("route", "unmeasured") for row in tasks)),
        }
        write(out_dir / "dataset_summary.json", json.dumps(summary, ensure_ascii=False, indent=2))
        write(out_dir / "selection.json", json.dumps(
            [{"name": row["name"], "selected": row.get("selected", True),
              "route": row.get("route"), "difficulty": row.get("difficulty"),
              "rl_eligible": row.get("rl_eligible", False),
              "rl_training": row.get("rl_training", False),
              "reason": row.get("selection_reason")} for row in tasks], ensure_ascii=False, indent=2))
        return summary
