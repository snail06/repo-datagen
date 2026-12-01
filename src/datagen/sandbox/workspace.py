"""为样本准备一个干净的工作目录：仓库在指定 commit 的文件 + 样本覆盖的 buggy 文件。"""
from __future__ import annotations

import contextlib
import subprocess
import tempfile
from pathlib import Path
from typing import Iterator

from datagen.core.schema import Sample


def base_commit(s: Sample) -> str:
    # 提交记录类样本回到父 commit（修改前状态）；bug 注入类样本基于当前 commit
    return s.source.get("parent") or s.source["commit"]


@contextlib.contextmanager
def prepare_workspace(s: Sample) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="ws_") as d:
        ws = Path(d)
        archive = subprocess.run(["git", "-C", s.source["repo_path"], "archive", base_commit(s)],
                                 check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(ws)], input=archive, check=True)
        overlay = {**s.context.get("buggy_files", {}), **s.context.get("test_files_after", {})}
        for rel, content in overlay.items():
            (ws / rel).parent.mkdir(parents=True, exist_ok=True)
            (ws / rel).write_text(content, "utf-8")
        subprocess.run(["git", "init", "-q"], cwd=ws, check=True)  # 让 git apply 可用
        yield ws
