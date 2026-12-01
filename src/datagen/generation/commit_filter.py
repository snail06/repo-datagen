"""Commit intent filtering and richer static complexity features."""
from __future__ import annotations

import re

CONVENTIONAL = re.compile(r"^\s*([a-zA-Z]+)(?:\([^)]*\))?!?\s*:")
FIX = re.compile(r"\b(?:fix(?:es|ed)?|bug|regression|crash|correct(?:s|ed)?|repair(?:s|ed)?|"
                 r"broken|issue)\b|修复|纠正|故障", re.I)
CHORE = {"chore", "docs", "doc", "style", "ci", "build", "test", "tests", "refactor",
         "revert", "deps", "release", "version"}
BRANCH = re.compile(r"\b(?:if|elif|else|for|while|match|case|except|catch|switch)\b")


def commit_intent(message: str) -> str:
    match = CONVENTIONAL.match(message or "")
    if match:
        kind = match.group(1).lower()
        if kind in CHORE:
            return "chore"
        if kind in {"fix", "bugfix", "hotfix"}:
            return "fix"
        if kind in {"feat", "feature"}:
            return "feature"
        return "other"
    if FIX.search(message or ""):
        return "fix"
    return "other"


def eligible_commit(message: str, *, changed_lines: int, files: int, hunks: int,
                    has_tests: bool, require_fix: bool = False,
                    min_changed_lines: int = 3, require_new_test: bool = False
                    ) -> tuple[bool, str]:
    intent = commit_intent(message)
    if intent == "chore":
        return False, "intent:chore"
    if files <= 0 or changed_lines <= 0:
        return False, "no_source_delta"
    if changed_lines < min_changed_lines:
        return False, "trivial:too_small"
    if require_fix and intent != "fix" and not FIX.search(message or ""):
        return False, "intent:not_fix"
    if require_new_test and not has_tests:
        return False, "no_test_change"
    return True, "ok"


def complexity_v2(patch: str, paths: list[str], tests: dict | list | None,
                  *, message: str = "", changed_symbols: int = 0) -> dict:
    hunks = sum(1 for line in patch.splitlines() if line.startswith("@@ "))
    added = [line[1:] for line in patch.splitlines()
             if line.startswith("+") and not line.startswith("+++")]
    removed = [line for line in patch.splitlines()
               if line.startswith("-") and not line.startswith("---")]
    lines = len(added) + len(removed)
    files = len(paths)
    top_levels = {path.split("/", 1)[0] for path in paths if path}
    cross_module = len(top_levels) > 1
    branches = sum(bool(BRANCH.search(line)) for line in added)
    issue_ref = bool(re.search(r"#\d+|https://[^\s]+/(?:issues|pull)/\d+", message or ""))
    symbol_weight = min(max(changed_symbols, 1), 12) * 0.4
    score = (min(lines, 80) / 10 + min(hunks, 8) + min(files, 6) * 2
             + symbol_weight + (2 if cross_module else 0)
             + (1 if branches >= 2 else 0) + (1 if issue_ref else 0))
    level = "hard" if score >= 9 else "medium" if score >= 4.5 else "easy"
    return {
        "level": level,
        "files": files,
        "hunks": hunks,
        "changed_lines": lines,
        "changed_symbols": changed_symbols,
        "cross_module": cross_module,
        "branch_lines": branches,
        "test_files": len(tests or []),
        "has_issue_ref": issue_ref,
        "score": round(score, 2),
        "method": "patch_complexity_v2",
    }


def rank_key(estimate: dict, *, related_tests: int = 0, operator: str = "") -> tuple:
    return (-float(estimate.get("score", 0)), -related_tests, operator,
            estimate.get("changed_lines", 0))
