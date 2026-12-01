from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable

from .schema import Sample


def git(path: str | Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True,
                         encoding="utf-8", errors="replace", timeout=90)
    return out.stdout.strip()


def run_parallel(fn: Callable[[Sample], None], samples: list[Sample], workers: int, stage: str) -> None:
    """并发处理样本；单条出错只淘汰该样本，不中断整批。"""
    def wrap(s: Sample):
        try:
            fn(s)
        except Exception as e:  # noqa: BLE001
            s.drop(f"{stage}:error:{type(e).__name__}")
            s.labels.setdefault("errors", []).append(f"{stage}: {e}")
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        list(ex.map(wrap, samples))


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
            n += 1
    return n


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]
