"""Static instruction-quality checks shared by generation and Harbor export."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

EXPECTED = re.compile(
    r"\b(?:expected|should|must|instead|rather than|correct(?:ly)?|should not|"
    r"ought to|error|fails?|crash(?:es)?)\b|期望|应当|应该|而不是|正确|报错|失败",
    re.I)
DIFF_MARKER = re.compile(r"(?m)^\s*(?:diff --git|@@\s|\+\+\+|---\s)")
SHA = re.compile(r"\b[a-f0-9]{7,40}\b", re.I)
GENERIC = {
    "index", "utils", "util", "main", "app", "test", "tests", "spec", "init", "__init__",
    "config", "settings", "types", "type", "model", "models", "client", "server", "service",
    "services", "api", "routes", "route", "handler", "handlers", "helper", "helpers", "core",
    "base", "schema", "schemas", "constant", "constants", "common", "shared", "lib", "src",
    "module", "modules", "view", "views", "component", "components", "page", "pages",
}


def _terms_from_sample(sample: Any) -> set[str]:
    terms: set[str] = set()
    context = sample.context or {}
    for key in ("files", "buggy_files", "test_files_after"):
        for path in (context.get(key) or {}):
            name = Path(path)
            for candidate in (name.stem, name.with_suffix("").as_posix()):
                if len(candidate) >= 4 and candidate.casefold() not in GENERIC:
                    terms.add(candidate)
    evidence = (sample.labels or {}).get("commit_evidence") or {}
    for group in ("changed_symbols", "changed_test_symbols"):
        for names in (evidence.get(group) or {}).values():
            for name in names or []:
                leaf = str(name).rsplit(".", 1)[-1]
                if len(leaf) >= 4 and leaf.casefold() not in GENERIC:
                    terms.add(leaf)
    function = context.get("function")
    if isinstance(function, str) and len(function) >= 4 and function.casefold() not in GENERIC:
        terms.add(function)
    return terms


def leak_terms(sample: Any) -> set[str]:
    return _terms_from_sample(sample)


def instruction_features(problem: str, sample: Any) -> dict[str, Any]:
    terms = _terms_from_sample(sample)
    found = []
    for term in sorted(terms):
        if re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", problem, re.I):
            found.append(term)
    return {
        "length": len(problem.strip()),
        "expected_behavior": bool(EXPECTED.search(problem)),
        "leaks": found,
        "contains_diff": bool(DIFF_MARKER.search(problem)),
        "contains_commit_hash": bool(SHA.search(problem)),
        "contains_code_fence": "```" in problem,
    }


def assess_instruction(problem: str, sample: Any, *, min_chars: int = 120,
                       max_chars: int = 4500, require_expected: bool = True,
                       allow_leak_terms: set[str] | None = None) -> list[str]:
    features = instruction_features(problem, sample)
    errors: list[str] = []
    if features["length"] < min_chars:
        errors.append("instruction_too_short")
    if features["length"] > max_chars:
        errors.append("instruction_too_long")
    if require_expected and not features["expected_behavior"]:
        errors.append("instruction_missing_expected_behavior")
    allowed = allow_leak_terms or set()
    leaks = [term for term in features["leaks"] if term not in allowed]
    if leaks:
        errors.append("instruction_leaks:" + ",".join(leaks[:5]))
    if features["contains_diff"]:
        errors.append("instruction_contains_diff")
    if features["contains_commit_hash"]:
        errors.append("instruction_contains_commit_hash")
    return errors


def instruction_label(problem: str, sample: Any) -> dict[str, Any]:
    features = instruction_features(problem, sample)
    return {"status": "pass" if not assess_instruction(problem, sample, min_chars=24,
                                                       require_expected=False) else "review",
            **features}
