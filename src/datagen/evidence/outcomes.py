"""Test-outcome algebra shared by the Docker evidence gate and Harbor cleaning.

The gate only trusts evidence that is stable across repeated trials and shows a
real assertion flip (fail before the fix, pass after it).  This module is pure
Python so it can be unit-tested without Docker.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

STATUSES = {"pass", "fail", "skip"}


def stable_outcomes(runs: Iterable[Any]) -> dict[str, str] | None:
    """Return the common per-test outcome map, or None if runs disagree.

    A run is accepted only when it is a valid observation (no infrastructure
    error, ``valid`` is true, non-empty outcomes, only pass/fail/skip statuses).
    Repeats must be byte-for-byte identical; a single flaky test rejects the
    candidate instead of being silently averaged away.
    """
    maps: list[dict[str, str]] = []
    for run in runs:
        if getattr(run, "infra_error", None):
            return None
        if not getattr(run, "valid", False):
            return None
        outcomes = getattr(run, "outcomes", None)
        if not isinstance(outcomes, dict) or not outcomes:
            return None
        if any(not isinstance(name, str) or status not in STATUSES for name, status in outcomes.items()):
            return None
        maps.append(dict(outcomes))
    if not maps:
        return None
    first = maps[0]
    if any(item != first for item in maps[1:]):
        return None
    return first


def compare_outcomes(nop: dict[str, str], oracle: dict[str, str],
                     required_modules: set[str] | None = None,
                     require_p2p: bool = True) -> dict[str, list[str]] | None:
    """Derive F2P/P2P from the before/after outcome maps.

    Allowed transitions:
      * ``fail`` -> ``pass``  : fail_to_pass
      * ``pass`` -> ``pass``  : pass_to_pass
      * ``skip`` -> ``skip``  : ignored

    Everything else (pass->fail, fail->fail, skip->pass, ...) invalidates the
    task because the test is not a stable behavioural witness.  At least one
    F2P test must come from a changed test module; P2P is required by default.
    """
    if not nop or not oracle or set(nop) != set(oracle):
        return None
    f2p: list[str] = []
    p2p: list[str] = []
    for name, before in nop.items():
        after = oracle[name]
        if before == "skip" and after == "skip":
            continue
        if before == "fail" and after == "pass":
            f2p.append(name)
        elif before == "pass" and after == "pass":
            p2p.append(name)
        else:
            return None
    if not f2p:
        return None
    if require_p2p and not p2p:
        return None
    if required_modules and not any(name.split("::", 1)[0] in required_modules for name in f2p):
        return None
    return {"fail_to_pass": sorted(f2p), "pass_to_pass": sorted(p2p)}


def failure_reason(nop: dict[str, str] | None, oracle: dict[str, str] | None,
                   required_modules: set[str] | None = None,
                   require_p2p: bool = True) -> str:
    """Human-readable diagnosis used in rejected.jsonl / summary.skipped."""
    if not nop or not oracle:
        return "evidence_flaky_or_invalid"
    if set(nop) != set(oracle):
        return "evidence_test_set_changed"
    f2p = [name for name, before in nop.items() if before == "fail" and oracle.get(name) == "pass"]
    p2p = [name for name, before in nop.items() if before == "pass" and oracle.get(name) == "pass"]
    invalid = [name for name, before in nop.items()
               if not ((before, oracle.get(name)) in {("fail", "pass"), ("pass", "pass"), ("skip", "skip")})]
    if invalid:
        return "evidence_unstable_transition"
    if not f2p:
        return "no_fail_to_pass"
    if required_modules and not any(name.split("::", 1)[0] in required_modules for name in f2p):
        return "f2p_outside_changed_module"
    if require_p2p and not p2p:
        return "no_pass_to_pass"
    return "no_stable_f2p_p2p"


def modules_from_spec(task_dir: Path) -> set[str]:
    """Read required test modules from ``tests/verification.json``."""
    spec_path = Path(task_dir) / "tests" / "verification.json"
    try:
        spec = json.loads(spec_path.read_text("utf-8"))
    except (OSError, ValueError):
        return set()
    modules = spec.get("required_modules") if isinstance(spec, dict) else None
    if not isinstance(modules, list) or not all(isinstance(item, str) for item in modules):
        return set()
    return set(modules)


def freeze_spec(task_dir: Path, f2p: list[str], p2p: list[str],
                *, evidence_version: int = 2) -> dict[str, Any]:
    """Write F2P/P2P into ``tests/verification.json`` and return the spec."""
    path = Path(task_dir) / "tests" / "verification.json"
    spec = json.loads(path.read_text("utf-8")) if path.is_file() else {}
    if not isinstance(spec, dict):
        raise ValueError("verification_manifest_invalid")
    spec.update(evidence_version=evidence_version,
                fail_to_pass=sorted(f2p), pass_to_pass=sorted(p2p))
    path.write_text(json.dumps(spec, sort_keys=True, indent=2), "utf-8")
    return spec
