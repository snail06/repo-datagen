"""Docker evidence gate: NOP/ORACLE contrast, F2P/P2P, and canaries."""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from datagen.core.schema import Sample
from datagen.evidence.classify import blocking_flags, classify_test_environment, source_files
from datagen.evidence.outcomes import (compare_outcomes, failure_reason, freeze_spec,
                                       modules_from_spec, stable_outcomes)
from datagen.evidence.trial import TrialRun, TrialRunner, task_digest

HUNK = re.compile(r"^@@ ")
FILE = re.compile(r"^diff --git ")


@dataclass
class EvidenceResult:
    status: str                       # verified | failed | skipped
    reason: str | None = None
    f2p: list[str] = field(default_factory=list)
    p2p: list[str] = field(default_factory=list)
    nop: list[TrialRun] = field(default_factory=list)
    oracle: list[TrialRun] = field(default_factory=list)
    canaries: dict[str, TrialRun] = field(default_factory=dict)
    image: str | None = None
    digest: str | None = None
    flags: list[str] = field(default_factory=list)

    @property
    def verified(self) -> bool:
        return self.status == "verified"


def _rewards(runs: list[TrialRun]) -> list[float | None]:
    return [run.reward for run in runs]


class EvidenceGate:
    def __init__(self, runner: TrialRunner, *, trials: int = 2, timeout: int = 600,
                 canaries: bool = True, require_p2p: bool = True,
                 allow_external: bool = False, min_valid: int = 2,
                 partial_canary: bool = True, noise_canary: bool = True,
                 workdir: Path | None = None):
        self.runner = runner
        self.workdir = Path(workdir) if workdir else None
        self.trials = max(1, int(trials))
        self.timeout = timeout
        self.canaries = canaries
        self.require_p2p = require_p2p
        self.allow_external = allow_external
        self.min_valid = max(1, int(min_valid))
        self.partial_canary = partial_canary
        self.noise_canary = noise_canary

    # ---------- canary patches ----------
    @staticmethod
    def partial_patch(patch: str) -> str | None:
        """Remove the largest hunk; the remaining patch must not fully solve.

        A file section left without any hunk is removed entirely, otherwise
        ``git apply`` rejects the whole patch.
        """
        lines = patch.splitlines(keepends=True)
        blocks: list[tuple[int, int]] = []
        start = None
        for index, line in enumerate(lines):
            if FILE.match(line):
                if start is not None:
                    blocks.append((start, index))
                start = index
        if start is not None:
            blocks.append((start, len(lines)))
        if not blocks:
            blocks = [(0, len(lines))]
        best = None
        for block_index, (block_start, block_end) in enumerate(blocks):
            hunks = [index for index in range(block_start, block_end) if HUNK.match(lines[index])]
            for hunk_index, hunk_start in enumerate(hunks):
                hunk_end = hunks[hunk_index + 1] if hunk_index + 1 < len(hunks) else block_end
                weight = sum(1 for line in lines[hunk_start:hunk_end]
                             if line[:1] in {"+", "-"} and not line.startswith(("+++", "---")))
                if best is None or weight > best[0]:
                    best = (weight, block_index, hunk_start, hunk_end)
        if best is None:
            return None
        _, block_index, hunk_start, hunk_end = best
        block_start, block_end = blocks[block_index]
        hunk_count = sum(1 for index in range(block_start, block_end) if HUNK.match(lines[index]))
        if hunk_count > 1:
            kept = lines[:hunk_start] + lines[hunk_end:]
        else:
            kept = lines[:block_start] + lines[block_end:]
        text = "".join(kept).strip()
        return text + "\n" if text else None

    @staticmethod
    def noise_patch(repo_dir: Path) -> str | None:
        """Append a harmless comment to a non-test source file."""
        for path in source_files(Path(repo_dir)):
            try:
                before = path.read_text("utf-8")
            except (OSError, UnicodeError):
                continue
            if "\0" in before:
                continue
            comment = "\n# datagen canary: no behavioural change\n" if path.suffix == ".py" else \
                "\n// datagen canary: no behavioural change\n"
            after = before + comment
            rel = path.relative_to(repo_dir).as_posix()
            diff = "".join(difflib.unified_diff(before.splitlines(keepends=True),
                                                after.splitlines(keepends=True),
                                                f"a/{rel}", f"b/{rel}"))
            return diff if diff.strip() else None
        return None

    # ---------- gate ----------
    def run(self, task_dir: Path, sample: Sample) -> EvidenceResult:
        task_dir = Path(task_dir)
        test_texts = {}
        for path in sorted((task_dir / "tests" / "files").rglob("*")):
            if path.is_file():
                test_texts[path.relative_to(task_dir / "tests" / "files").as_posix()] = \
                    path.read_text("utf-8", "ignore")
        if not test_texts:
            return EvidenceResult("skipped", "no_hidden_tests")
        flags = classify_test_environment(test_texts)
        blocking = blocking_flags(flags, self.allow_external)
        if blocking:
            return EvidenceResult("skipped", "env:" + ",".join(sorted(blocking)),
                                  flags=sorted(flags))
        image, build_log = self.runner.build(task_dir)
        if not image:
            reason = "env:docker_unavailable" if build_log == "docker_unavailable" else "env:build_failed"
            result = EvidenceResult("failed", reason, flags=sorted(flags))
            result.image = None
            sample.labels["evidence"] = self._label(result)
            return result
        digest = task_digest(task_dir)
        base = (self.workdir or (task_dir.parent.parent / "evidence")) / task_dir.name
        nop = [self.runner.run(task_dir, image, patch=None, root=base / f"nop-{i}",
                               timeout=self.timeout)
               for i in range(self.trials)]
        oracle = []
        solution = task_dir / "solution" / "fix.patch"
        for i in range(self.trials):
            oracle.append(self.runner.run(
                task_dir, image, patch=None if (task_dir / "solution" / "solve.sh").is_file() else solution,
                root=base / f"oracle-{i}",
                timeout=self.timeout,
                use_solution=(task_dir / "solution" / "solve.sh").is_file()))
        result = EvidenceResult("failed", None, nop=nop, oracle=oracle, image=image,
                                digest=digest, flags=sorted(flags))
        infra = next((run.infra_error for run in (*nop, *oracle) if run.infra_error), None)
        if infra:
            if (infra == "missing_observation" and all(not run.valid for run in oracle)
                    and any(run.valid for run in nop)):
                result.reason = "oracle_fails"
            else:
                result.reason = f"env:{infra}"
            sample.labels["evidence"] = self._label(result)
            return result
        if any(not run.valid for run in (*nop, *oracle)):
            result.reason = "evidence_invalid_observation"
            sample.labels["evidence"] = self._label(result)
            return result
        before, after = stable_outcomes(nop), stable_outcomes(oracle)
        if before is None or after is None:
            result.reason = "evidence_flaky"
            sample.labels["evidence"] = self._label(result)
            return result
        modules = modules_from_spec(task_dir)
        sets = compare_outcomes(before, after, modules, self.require_p2p)
        if not sets:
            result.reason = failure_reason(before, after, modules, self.require_p2p)
            sample.labels["evidence"] = self._label(result)
            return result
        result.f2p, result.p2p = sets["fail_to_pass"], sets["pass_to_pass"]
        if self.canaries:
            if self.partial_canary:
                partial = self.partial_patch(sample.reference or "")
                if partial:
                    patch_path = self._write_patch(task_dir, "partial.patch", partial)
                    trial = self.runner.run(task_dir, image, patch=patch_path,
                                            root=base / "canary-partial",
                                            timeout=self.timeout, require_observation=False)
                    result.canaries["partial_patch"] = trial
                    if trial.infra_error:
                        result.reason = f"canary_infra:{trial.infra_error}"
                    elif (trial.reward or 0) >= 1:
                        result.reason = "canary_partial_passes"
            if self.noise_canary:
                noise = self.noise_patch(task_dir / "environment" / "repo")
                if noise:
                    patch_path = self._write_patch(task_dir, "noise.patch", noise)
                    trial = self.runner.run(task_dir, image, patch=patch_path,
                                            root=base / "canary-noise",
                                            timeout=self.timeout, require_observation=False)
                    result.canaries["noise"] = trial
                    if trial.infra_error:
                        result.reason = f"canary_infra:{trial.infra_error}"
                    elif (trial.reward or 0) >= 1:
                        result.reason = "canary_noise_passes"
        if result.reason:
            sample.labels["evidence"] = self._label(result)
            return result
        result.status = "verified"
        self.freeze(task_dir, sample, result)
        return result

    def freeze(self, task_dir: Path, sample: Sample, result: EvidenceResult) -> None:
        freeze_spec(task_dir, result.f2p, result.p2p, evidence_version=2)
        evidence = {
            "schema": 1,
            "verification": "docker-evidence",
            "image": result.image,
            "content_sha256": result.digest,
            "trials": self.trials,
            "nop": [_run_dict(run) for run in result.nop],
            "oracle": [_run_dict(run) for run in result.oracle],
            "canaries": {name: _run_dict(run) for name, run in result.canaries.items()},
            "fail_to_pass": result.f2p,
            "pass_to_pass": result.p2p,
            "environment_flags": result.flags,
        }
        (Path(task_dir) / "tests" / "evidence.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2), "utf-8")
        sample.labels["evidence"] = self._label(result)

    def _write_patch(self, task_dir: Path, name: str, patch: str) -> Path:
        folder = (self.workdir or (Path(task_dir).parent.parent / "evidence")) / Path(task_dir).name
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text(patch, "utf-8")
        return path

    @staticmethod
    def _label(result: EvidenceResult) -> dict[str, Any]:
        return {
            "status": result.status,
            "reason": result.reason,
            "f2p": result.f2p,
            "p2p": result.p2p,
            "nop": _rewards(result.nop),
            "oracle": _rewards(result.oracle),
            "canaries": {name: run.reward for name, run in result.canaries.items()},
            "verification": "docker-evidence" if result.status == "verified" else "failed",
            "image": result.image,
            "content_sha256": result.digest,
            "environment_flags": result.flags,
        }


def _run_dict(run: TrialRun) -> dict[str, Any]:
    return {"reward": run.reward, "valid": run.valid, "exit_code": run.exit_code,
            "infra_error": run.infra_error, "outcomes": run.outcomes}
