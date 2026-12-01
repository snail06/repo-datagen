"""Dataset statistics, manifest and rejected-artifact reporting."""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def _difficulty(sample) -> str:
    labels = sample.labels or {}
    return (labels.get("difficulty") or {}).get("level") or "unmeasured"


def _static_level(sample) -> str:
    labels = sample.labels or {}
    return ((labels.get("complexity_v2") or {}).get("level")
            or (labels.get("estimated_difficulty") or {}).get("level") or "unknown")


def _source(sample) -> str:
    generator = (sample.source or {}).get("generator", "")
    if generator == "workbench_mutations":
        return "mutation"
    if generator == "historical_regression":
        return "historical_regression"
    if generator:
        return "commit"
    return "unknown"


def _module(sample) -> str:
    context = sample.context or {}
    for key in ("files", "buggy_files"):
        paths = list((context.get(key) or {}).keys())
        if paths:
            parts = paths[0].split("/")
            return "/".join(parts[:2]) if len(parts) > 1 else parts[0]
    return "unknown"


def compute_stats(samples: Iterable[Any]) -> dict[str, Any]:
    rows = list(samples)
    alive = [s for s in rows if s.alive]
    measured = Counter(_difficulty(s) for s in alive)
    static = Counter(_static_level(s) for s in alive)
    routes = Counter(((s.labels or {}).get("difficulty") or {}).get("policy", "unmeasured")
                     for s in alive)
    evidence = Counter(((s.labels or {}).get("evidence") or {}).get("status", "none")
                       for s in alive)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "num_samples": len(rows),
        "num_alive": len(alive),
        "static_difficulty": dict(static),
        "measured_difficulty": dict(measured),
        "routes": dict(routes),
        "evidence": dict(evidence),
        "sources": dict(Counter(_source(s) for s in alive)),
        "modules": dict(Counter(_module(s) for s in alive).most_common(20)),
        "operators": dict(Counter((s.labels or {}).get("mutation_operator")
                                 for s in alive if (s.labels or {}).get("mutation_operator"))),
        "splits": dict(Counter((s.labels or {}).get("split", "unassigned") for s in alive)),
        "instruction_fallback": sum(
            1 for s in alive
            if ((s.labels or {}).get("instruction_quality") or {}).get("fallback") is True),
        "drop_reasons": dict(Counter(s.dropped for s in rows if s.dropped)),
    }


def write_reports(root: Path, samples: Iterable[Any], *, name: str,
                  config: dict[str, Any] | None = None,
                  source_head: str | None = None) -> dict[str, Any]:
    root = Path(root)
    rows = list(samples)
    stats = compute_stats(rows)
    (root / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2), "utf-8")
    manifest = {
        "name": name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_head": source_head,
        "num_samples": len(rows),
        "num_alive": stats["num_alive"],
        "difficulty": stats["measured_difficulty"],
        "routes": stats["routes"],
        "evidence": stats["evidence"],
        "config": config or {},
    }
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), "utf-8")
    with (root / "rejected.jsonl").open("w", encoding="utf-8") as file:
        for sample in rows:
            if sample.alive:
                continue
            file.write(json.dumps({"id": sample.id, "kind": sample.kind,
                                   "reason": sample.dropped, "source": sample.source,
                                   "labels": {k: v for k, v in (sample.labels or {}).items()
                                              if k in ("evidence", "difficulty", "estimated_difficulty")}},
                                  ensure_ascii=False) + "\n")
    return stats
