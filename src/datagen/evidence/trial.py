"""Docker-backed trial runner for generated Harbor tasks.

The runner deliberately does not need the ``harbor`` CLI.  It builds the task's
own ``environment/Dockerfile`` and executes the task's own ``tests/test.sh``,
which already writes ``/logs/verifier/reward.txt`` and
``/logs/verifier/test-outcomes.json`` through ``candidate_verifier.py``.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


@dataclass
class TrialRun:
    ok: bool
    reward: float | None = None
    outcomes: dict[str, str] | None = None
    valid: bool = False
    exit_code: int | None = None
    log: str = ""
    infra_error: str | None = None
    digest: str | None = None
    image: str | None = None

    def as_dict(self) -> dict:
        return {"ok": self.ok, "reward": self.reward, "outcomes": self.outcomes,
                "valid": self.valid, "exit_code": self.exit_code,
                "infra_error": self.infra_error, "digest": self.digest, "image": self.image}


class TrialRunner(Protocol):
    def build(self, task_dir: Path, tag: str | None = None) -> tuple[str | None, str]:
        ...

    def run(self, task_dir: Path, image: str, *, patch: Path | None, root: Path,
            timeout: int = 600, use_solution: bool = False,
            require_observation: bool = True) -> TrialRun:
        ...


def task_digest(task_dir: Path) -> str:
    """Content hash of every file in a task directory."""
    hashes = {}
    for path in sorted(Path(task_dir).rglob("*")):
        if path.is_file():
            with path.open("rb") as stream:
                hashes[path.relative_to(task_dir).as_posix()] = hashlib.file_digest(
                    stream, "sha256").hexdigest()
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


class DockerTrialRunner:
    def __init__(self, docker: str = "docker", network: str = "none", cpus: str = "2",
                 memory: str = "4g", pids_limit: int = 512, build_timeout: int = 1800):
        self.docker = docker
        self.network = network
        self.cpus = cpus
        self.memory = memory
        self.pids_limit = pids_limit
        self.build_timeout = build_timeout

    def available(self) -> bool:
        return shutil.which(self.docker) is not None

    def build(self, task_dir: Path, tag: str | None = None) -> tuple[str | None, str]:
        digest = task_digest(task_dir)
        tag = tag or f"datagen-task:{digest[:16]}"
        if not self.available():
            return None, "docker_unavailable"
        exists = subprocess.run([self.docker, "image", "inspect", tag],
                                capture_output=True, text=True)
        if exists.returncode == 0:
            return tag, ""
        environment = Path(task_dir) / "environment"
        context = environment if (environment / "Dockerfile").is_file() else Path(task_dir)
        try:
            build = subprocess.run([self.docker, "build", "-f", str(context / "Dockerfile"),
                                    "-t", tag, str(context)],
                                   capture_output=True, text=True, timeout=self.build_timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            return None, f"build_error:{getattr(error, 'strerror', None) or type(error).__name__}"
        if build.returncode != 0:
            tail = (build.stdout + build.stderr)[-4000:]
            return None, f"build_failed:{tail}"
        return tag, ""

    def run(self, task_dir: Path, image: str, *, patch: Path | None, root: Path,
            timeout: int = 600, use_solution: bool = False,
            require_observation: bool = True) -> TrialRun:
        if not self.available():
            return TrialRun(ok=False, infra_error="docker_unavailable")
        logs = Path(root) / "logs"
        if logs.exists():
            shutil.rmtree(logs)
        logs.mkdir(parents=True, exist_ok=True)
        mounts = [("-v", f"{Path(task_dir) / 'tests'}:/tests:ro"), ("-v", f"{logs}:/logs")]
        solution = Path(task_dir) / "solution"
        if use_solution and solution.is_dir():
            mounts.append(("-v", f"{solution}:/solution:ro"))
        if patch is not None:
            mounts.append(("-v", f"{Path(patch).parent}:/cand:ro"))
        if use_solution and (solution / "solve.sh").is_file():
            command = "set -e; bash /solution/solve.sh; bash /tests/test.sh"
        elif patch is not None:
            command = ("set -e; cd /workspace; git apply --unidiff-zero --recount "
                       f"/cand/{Path(patch).name}; bash /tests/test.sh")
        else:
            command = "set -e; bash /tests/test.sh"
        cmd = [self.docker, "run", "--rm", f"--network={self.network}", f"--cpus={self.cpus}",
               f"--memory={self.memory}", f"--pids-limit={self.pids_limit}",
               "--security-opt=no-new-privileges"]
        for flag, value in mounts:
            cmd += [flag, value]
        cmd += [image, "bash", "-lc", command]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                                  env={**os.environ, "DOCKER_CLI_HINTS": "false"})
        except FileNotFoundError:
            return TrialRun(ok=False, infra_error="docker_unavailable")
        except subprocess.TimeoutExpired:
            return TrialRun(ok=False, infra_error="timeout")
        log = (proc.stdout + proc.stderr)[-8000:]
        reward_path = logs / "verifier" / "reward.txt"
        outcomes_path = logs / "verifier" / "test-outcomes.json"
        reward = None
        outcomes = None
        valid = False
        if reward_path.is_file():
            try:
                reward = float(reward_path.read_text("utf-8").strip())
            except ValueError:
                reward = None
        if outcomes_path.is_file():
            try:
                details = json.loads(outcomes_path.read_text("utf-8"))
                if isinstance(details, dict):
                    raw = details.get("outcomes")
                    if isinstance(raw, dict) and all(isinstance(k, str) and isinstance(v, str)
                                                     for k, v in raw.items()):
                        outcomes = raw
                    valid = (details.get("schema") == 1 and details.get("valid") is True
                             and not details.get("missing_modules"))
            except (OSError, ValueError):
                outcomes = None
        infra = None
        if proc.returncode in (125, 126, 127):
            infra = "container_error"
        elif require_observation and outcomes is None:
            infra = "missing_observation"
        ok = proc.returncode == 0 and infra is None
        return TrialRun(ok=ok, reward=reward, outcomes=outcomes, valid=valid,
                        exit_code=proc.returncode, log=log, infra_error=infra,
                        image=image)
