"""Clean existing Harbor task directories or ZIP archives."""
from __future__ import annotations

import json
import hashlib
import re
import shutil
import stat
import subprocess
import tomllib
import zipfile
from collections import Counter
from pathlib import Path, PurePosixPath

MAX_BYTES = 512 * 1024 * 1024
MAX_FILES = 50_000


def harbor_clean_config(data, name):
    input_id = data.get("input_id")
    if input_id:
        if not isinstance(input_id, str) or not re.fullmatch(r"[a-f0-9]{32}", input_id):
            raise ValueError("Harbor 数据集 ID 无效")
        location = None
    else:
        location = data.get("input_path")
        if not isinstance(location, str) or not 1 <= len(location) <= 2048:
            raise ValueError("请输入 Harbor 目录或 ZIP 的绝对路径")
        path = Path(location)
        if not path.is_absolute() or not (path.is_dir() or path.is_file() and path.suffix.lower() == ".zip"):
            raise ValueError("Harbor 输入必须是本地任务目录或 ZIP")
    mode = data.get("harbor_mode", "format")
    if mode not in ("format", "grader", "docker", "calibrated"):
        raise ValueError("请选择 Harbor 校验级别")
    harbor_trials = data.get("harbor_trials", 2)
    if type(harbor_trials) is not int or not 1 <= harbor_trials <= 5:
        raise ValueError("Docker 证据重复次数须为 1 至 5")
    agent, model = data.get("harbor_agent", ""), data.get("harbor_model", "")
    attempts = data.get("harbor_attempts", 5)
    if type(attempts) is not int or not 3 <= attempts <= 20:
        raise ValueError("基准模型试验次数须为 3 至 20")
    lower, upper = data.get("min_rate", .2), data.get("max_rate", .8)
    if any(type(x) not in (int, float) for x in (lower, upper)) or not 0 <= lower < upper <= 1:
        raise ValueError("通过率区间须满足 0 ≤ 下限 < 上限 ≤ 1")
    if mode != "format" and data.get("trust_harbor_tasks") is not True:
        raise ValueError("运行评测前，请确认信任任务中的环境和脚本")
    if mode == "calibrated" and (not isinstance(agent, str) or not isinstance(model, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", agent)
        or agent.lower() in ("oracle", "nop")
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@+-]{0,159}", model)):
        raise ValueError("请输入基准 Agent 和模型 ID")
    return dict(operation="clean", input_format="harbor", name=name, input_id=input_id,
                input_path=location, harbor_mode=mode, harbor_agent=agent if mode == "calibrated" else "",
                harbor_model=model if mode == "calibrated" else "", harbor_attempts=attempts,
                harbor_trials=harbor_trials,
                min_rate=lower, max_rate=upper,
                require_test_evidence=data.get("require_test_evidence") is True)


def safe_parts(name):
    parts = name.rstrip("/").split("/")
    if not parts or any(not part or part in (".", "..") or part.casefold() == ".git"
                        or part.endswith((".", " ")) or PurePosixPath(part).is_reserved()
                        or re.search(r'[\\:<>"|?*\x00-\x1f]', part) for part in parts):
        raise ValueError("Harbor 输入包含不安全的路径")
    # is_reserved() is platform-specific on older Python versions.
    if any(re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part, re.I)
           for part in parts):
        raise ValueError("Harbor 输入包含系统保留文件名")
    return parts


def stage_input(source, target):
    """Materialize a bounded copy; never follow symlinks or junctions."""
    total = 0
    seen = set()
    spellings = {}

    def reserve(name, size):
        nonlocal total
        parts = safe_parts(name)
        key = "/".join(parts).casefold()
        for length in range(1, len(parts) + 1):
            spelling = "/".join(parts[:length])
            if spellings.setdefault(spelling.casefold(), spelling) != spelling:
                raise ValueError("Harbor 输入包含仅大小写不同的路径")
        total += size
        if key in seen or len(seen) >= MAX_FILES or total > MAX_BYTES:
            raise ValueError("Harbor 输入有重复路径或超过 512 MiB / 50000 项限制")
        seen.add(key)
        return target.joinpath(*parts)

    if source.is_symlink() or getattr(source.lstat(), "st_file_attributes", 0) & 0x400:
        raise ValueError("Harbor 输入须使用真实目录或文件")
    if source.is_file():
        try:
            with zipfile.ZipFile(source) as archive:
                for item in archive.infolist():
                    mode = stat.S_IFMT(item.external_attr >> 16)
                    if mode not in (0, stat.S_IFREG, stat.S_IFDIR):
                        raise ValueError("Harbor ZIP 含链接或特殊文件")
                    dest = reserve(item.filename, item.file_size)
                    if item.is_dir():
                        dest.mkdir(parents=True, exist_ok=True)
                    else:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with archive.open(item) as src, dest.open("xb") as out:
                            shutil.copyfileobj(src, out)
                        if item.external_attr >> 16 & 0o111:
                            dest.chmod(0o755)
        except (zipfile.BadZipFile, RuntimeError) as error:
            raise ValueError("Harbor ZIP 无法读取") from error
    else:
        def visit(directory):
            for entry in directory.iterdir():
                info = entry.lstat()
                if entry.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise ValueError("Harbor 目录含链接或重解析点")
                rel = entry.relative_to(source).as_posix()
                if stat.S_ISDIR(info.st_mode):
                    reserve(rel, 0).mkdir(parents=True, exist_ok=True)
                    visit(entry)
                elif stat.S_ISREG(info.st_mode):
                    dest = reserve(rel, info.st_size)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(entry, dest)
                else:
                    raise ValueError("Harbor 目录含特殊文件")
        visit(source)


def format_errors(task):
    required = ("task.toml", "instruction.md")
    errors = [name for name in required if not (task / name).is_file() or not (task / name).stat().st_size]
    if errors:
        return errors
    try:
        config = tomllib.loads((task / "task.toml").read_text("utf-8"))
        if any(key in config and not isinstance(config[key], dict) for key in ("environment", "verifier", "agent")):
            return ["task.toml:sections"]
        environment = config.get("environment", {})
        if not (environment.get("docker_image") or any((task / "environment" / name).is_file() for name in
                  ("Dockerfile", "docker-compose.yaml", "docker-compose.yml", "Apptainer.def"))):
            errors.append("environment/spec")
        if not any((task / "tests" / name).is_file() and (task / "tests" / name).read_text("utf-8").strip()
                   for name in ("test.sh", "test.bat", "test.cmd", "test.ps1")):
            errors.append("tests/entrypoint")
        if not (task / "instruction.md").read_text("utf-8").strip():
            errors.append("instruction.md")
    except (ValueError, UnicodeError):
        errors.append("invalid_toml_or_encoding")
    return errors


def task_digest(task):
    hashes = {}
    for path in sorted(task.rglob("*")):
        if path.is_file():
            with path.open("rb") as stream:
                hashes[path.relative_to(task).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def run_trials(executable, task, folder, agent, attempts, model=""):
    folder.mkdir(parents=True)
    cmd = [executable, "run", "-p", str(task), "-a", agent, "-e", "docker", "-n", "1",
           "-k", str(attempts), "-o", str(folder), "--job-name", "trial-job"]
    if model:
        cmd += ["-m", model]
    with (folder / "harbor.log").open("wb") as log:
        try:
            run = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                 timeout=7200, check=False)
        except subprocess.TimeoutExpired:
            return [None] * attempts
    trials = []
    for result in sorted((folder / "trial-job").glob("*/result.json")):
        try:
            content = result.read_bytes()
            data = json.loads(content)
            if data.get("task_name") != task.name or data.get("exception_info") or data.get("reward_valid") is False:
                continue
            values = (data.get("verifier_result") or {}).get("rewards")
            if not isinstance(values, dict) or not values:
                continue
            reward = values.get("reward") if len(values) > 1 else next(iter(values.values()))
            if type(reward) not in (float, int) or not 0 <= reward <= 1:
                continue
            observation = result.parent / "verifier" / "test-outcomes.json"
            measured = None
            if observation.is_file() and observation.stat().st_size <= 4 * 1024 * 1024:
                evidence = observation.read_bytes()
                measured = {"data": json.loads(evidence), "sha256": hashlib.sha256(evidence).hexdigest()}
            trials.append({"reward": reward, "result_sha256": hashlib.sha256(content).hexdigest(),
                           "observation": measured})
        except (OSError, ValueError, AttributeError):
            continue
    if run.returncode or len(trials) > attempts:
        return [None] * attempts
    return trials + [None] * (attempts - len(trials))


def trial_rewards(trials):
    return [trial["reward"] if trial else None for trial in trials]


def discover_test_sets(oracle, nop, modules):
    """Accept only repeated, comparable test collections with a real assertion flip."""
    def read_outcomes(trials):
        observations = [trial and trial["observation"] for trial in trials]
        if not all(observations):
            return None
        data = [observation["data"] for observation in observations]
        if any(not isinstance(record, dict) or record.get("schema") != 1 or record.get("valid") is not True
               or not isinstance(record.get("outcomes"), dict) for record in data):
            return None
        outcomes = [record["outcomes"] for record in data]
        return outcomes[0] if all(item == outcomes[0] for item in outcomes) else None

    after, before = read_outcomes(oracle), read_outcomes(nop)
    if not after or not before or after.keys() != before.keys():
        return None
    if any(not isinstance(name, str) or not isinstance(after[name], str) or not isinstance(status, str)
           or (status, after[name]) not in {("pass", "pass"), ("fail", "pass"), ("skip", "skip")}
           for name, status in before.items()):
        return None
    f2p = sorted(name for name, status in before.items() if status == "fail")
    p2p = sorted(name for name, status in before.items() if status == "pass")
    if not p2p or not any(name.split("::", 1)[0] in modules for name in f2p):
        return None
    return {"fail_to_pass": f2p, "pass_to_pass": p2p}


def trial_evidence(trials):
    return [None if trial is None else {
        "reward": trial["reward"], "result_sha256": trial["result_sha256"],
        "test_outcomes_sha256": (trial["observation"] or {}).get("sha256"),
    } for trial in trials]


def check_grader(executable, task, folder, row, require_test_evidence=False):
    spec_path = task / "tests" / "verification.json"
    spec = json.loads(spec_path.read_text("utf-8")) if spec_path.is_file() else {}
    if not isinstance(spec, dict):
        return "harbor_grader:invalid_manifest"
    if require_test_evidence and spec.get("evidence_version") != 1:
        return "harbor_grader:test_evidence_not_available"
    oracle = run_trials(executable, task, folder / "oracle", "oracle", 2)
    nop = run_trials(executable, task, folder / "nop", "nop", 2)
    rewards = trial_rewards(oracle), trial_rewards(nop)
    row["grader"] = {"oracle": rewards[0], "nop": rewards[1], "kind": "controls",
                     "trials": {"oracle": trial_evidence(oracle), "nop": trial_evidence(nop)}}
    if any(None in group for group in rewards):
        return "harbor_grader:invalid_trial"
    if rewards != ([1, 1], [0, 0]):
        return "harbor_grader:contrast_failed"
    if spec.get("evidence_version") != 1:
        return None
    modules = spec.get("required_modules")
    if not isinstance(modules, list) or not modules or not all(isinstance(path, str) for path in modules):
        return "harbor_grader:invalid_manifest"
    sets = discover_test_sets(oracle, nop, set(modules))
    if not sets:
        return "harbor_grader:no_stable_f2p_p2p"
    frozen = {key: spec.get(key) for key in sets}
    if any(value is not None for value in frozen.values()):
        if frozen != sets:
            return "harbor_grader:test_manifest_mismatch"
    else:
        spec.update(sets)
        spec_path.write_text(json.dumps(spec, sort_keys=True, indent=2), "utf-8")
        checked_oracle = run_trials(executable, task, folder / "frozen-oracle", "oracle", 1)
        checked_nop = run_trials(executable, task, folder / "frozen-nop", "nop", 1)
        row["grader"]["frozen_trials"] = {"oracle": trial_evidence(checked_oracle), "nop": trial_evidence(checked_nop)}
        if (trial_rewards(checked_oracle) != [1] or trial_rewards(checked_nop) != [0]
            or discover_test_sets(checked_oracle, checked_nop, set(modules)) != sets):
            return "harbor_grader:frozen_manifest_failed"
    row["grader"].update(kind="f2p_p2p", **sets)
    return None


def clean_harbor(root, source, config, progress):
    mode = config["harbor_mode"]
    executable = shutil.which("harbor") if mode in ("grader", "calibrated") else None
    if mode in ("grader", "calibrated") and (not executable or not shutil.which("docker")):
        raise ValueError("动态清洗需要 PATH 中可用的 Harbor CLI 和 Docker")
    if mode == "docker" and not shutil.which("docker"):
        raise ValueError("Docker 证据清洗需要 PATH 中可用的 Docker")
    if source.is_dir() and root.resolve().is_relative_to(source.resolve()):
        raise ValueError("Harbor 输入目录不能包含当前运行目录")
    staging = root / "harbor-input"
    staging.mkdir()
    stage_input(source, staging)
    # A single task and a dataset with a wrapper folder are both supported.
    tasks = sorted({p.parent for marker in ("task.toml", "instruction.md")
                    for p in staging.rglob(marker)
                    if marker == "task.toml" or p.parent == staging or any((p.parent / name).exists() for name in
                                                  ("environment", "tests", "solution"))})
    tasks = [task for task in tasks if not any(parent in tasks for parent in task.parents)]
    if not tasks:
        raise ValueError("未发现 Harbor 任务目录")
    names = [task.name if task != staging else (source.stem if source.is_file() else source.name)
             for task in tasks]
    if any(not name for name in names) or len({name.casefold() for name in names}) != len(names):
        raise ValueError("Harbor 数据集包含重名任务目录")
    out = root / "export" / "harbor_cleaned"
    out.mkdir(parents=True)
    records = [{"name": name, "format_errors": format_errors(task)} for name, task in zip(names, tasks)]
    funnel = []

    def record(stage):
        funnel.append({"stage": stage, "alive": sum("reason" not in row for row in records), "total": len(tasks)})
        progress(funnel)

    record("input")
    for row in records:
        if row["format_errors"]:
            row["reason"] = "harbor_format:invalid"
    record("harbor_format")
    # Normalize task names and ensure jobs use only staged files.
    survivors = []
    for index, (task, row) in enumerate(zip(tasks, records)):
        if "reason" in row:
            continue
        safe_parts(row["name"])
        dest = out / row["name"]
        shutil.copytree(task, dest)
        survivors.append((index, dest, row))
    if mode == "docker":
        from datagen.core.schema import Sample
        from datagen.evidence.gate import EvidenceGate
        from datagen.evidence.trial import DockerTrialRunner

        gate = EvidenceGate(
            DockerTrialRunner(), trials=config.get("harbor_trials", 2),
            timeout=config.get("harbor_timeout", 600),
            workdir=root / "harbor-evidence")
        for index, task, row in survivors:
            fix = task / "solution" / "fix.patch"
            reference = fix.read_text("utf-8", "ignore") if fix.is_file() else ""
            sample = Sample(kind="bug_fix", problem="", reference=reference,
                            context={}, source={}, labels={})
            row["input_content_sha256"] = task_digest(task)
            result = gate.run(task, sample)
            row["verification"] = "docker-evidence" if result.verified else "failed"
            row["f2p"], row["p2p"] = result.f2p, result.p2p
            if not result.verified:
                row["reason"] = result.reason or "harbor_docker:failed"
        record("harbor_docker")
    if executable:
        for index, task, row in survivors:
            if not any((task / "solution" / name).is_file()
                       for name in ("solve.sh", "solve.bat", "solve.cmd", "solve.ps1")):
                row["reason"] = "harbor_grader:no_oracle"
                continue
            folder = root / "harbor-trials" / str(index)
            row["input_content_sha256"] = task_digest(task)
            try:
                reason = check_grader(executable, task, folder, row, config.get("require_test_evidence", False))
            except (ValueError, OSError):
                reason = "harbor_grader:invalid_manifest_or_artifacts"
            if reason:
                row["reason"] = reason
        record("harbor_grader")
    if mode == "calibrated":
        for index, task, row in survivors:
            if "reason" in row:
                continue
            trials = run_trials(executable, task, root / "harbor-trials" / str(index) / "baseline",
                                 config["harbor_agent"], config["harbor_attempts"], config["harbor_model"])
            rewards = trial_rewards(trials)
            valid = [reward for reward in rewards if reward is not None]
            rate = sum(reward == 1 for reward in valid) / len(valid) if valid else None
            row["difficulty"] = {"agent": config["harbor_agent"], "model": config["harbor_model"],
                                 "rewards": rewards, "pass_rate": rate, "valid_trials": len(valid),
                                 "trials": trial_evidence(trials)}
            if len(valid) != config["harbor_attempts"]:
                row["reason"] = "harbor_difficulty:insufficient_trials"
            else:
                row["difficulty"]["level"] = "hard" if rate < .2 else "medium" if rate < .7 else "easy"
                if not config["min_rate"] <= rate <= config["max_rate"]:
                    row["reason"] = "harbor_difficulty:outside_range"
        record("harbor_difficulty")
    for _, task, row in survivors:
        if "reason" in row and task.resolve().parent == out.resolve():
            shutil.rmtree(task)
        elif "reason" not in row:
            row["content_sha256"] = task_digest(task)
    count = sum("reason" not in row for row in records)
    summary = {"num_tasks": count, "level": mode, "tasks": records,
               "num_f2p_p2p": sum("reason" not in row and row.get("grader", {}).get("kind") == "f2p_p2p"
                                  for row in records)}
    (out / "dataset_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), "utf-8")
    if staging.resolve().parent == root.resolve():
        shutil.rmtree(staging)
    return {"count": count, "funnel": funnel, "exports": {"harbor_cleaned": summary},
            "drop_reasons": dict(Counter(row["reason"] for row in records if "reason" in row))}
