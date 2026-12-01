"""基于提交记录生成样本（CommitPack / SWE-bench 思路）。

一个 commit 可派生多种样本：
- code_edit：commit message 作为需求，diff 作为参考答案
- commit_message：diff 作为输入，message 作为参考答案
若 commit 同时改了测试，标记 touches_tests，可进入 Harbor 线做成可验证任务。
"""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Iterator

from datagen.core.base import Generator
from datagen.core.registry import register
from datagen.core.schema import RepoSnapshot, Sample
from datagen.sources.git_repo import is_test_path


@register("generator", "commit_history")
class CommitHistoryGenerator(Generator):
    def __init__(self, ctx, max_commits: int = 500, max_files: int = 3, max_changed_lines: int = 200,
                 min_message_chars: int = 10, file_exts: list[str] | None = None,
                 tasks: list[str] | None = None, require_tests: bool = False):
        super().__init__(ctx)
        self.max_commits = max_commits
        self.max_files = max_files
        self.max_changed_lines = max_changed_lines
        self.min_message_chars = min_message_chars
        self.file_exts = set(file_exts) if file_exts else None
        self.tasks = tasks or ["code_edit", "commit_message"]
        self.require_tests = require_tests

    def generate(self, snap: RepoSnapshot) -> Iterator[Sample]:
        from pydriller import Repository

        count = 0
        repo = Repository(snap.path, to_commit=snap.commit, only_no_merge=True, order="reverse")
        for c in repo.traverse_commits():
            if count >= self.max_commits:
                break
            msg = (c.msg or "").strip()
            if len(msg) < self.min_message_chars or c.lines > self.max_changed_lines:
                continue
            code_mods = [m for m in c.modified_files
                         if m.change_type.name == "MODIFY" and m.source_code_before is not None
                         and not is_test_path(m.new_path or "")
                         and (self.file_exts is None or Path(m.new_path).suffix in self.file_exts)]
            test_mods = [m for m in c.modified_files if is_test_path(m.new_path or m.old_path or "")]
            if not code_mods or len(code_mods) > self.max_files:
                continue
            if self.require_tests and not test_mods:
                continue

            diff = "\n".join(f"--- a/{m.old_path}\n+++ b/{m.new_path}\n{m.diff}" for m in code_mods)
            base = {
                "context": {"files": {m.old_path: m.source_code_before for m in code_mods},
                            "diff": diff, "touches_tests": bool(test_mods),
                            "test_files_after": {m.new_path: m.source_code for m in test_mods
                                                 if m.source_code is not None}},
                "source": {"repo": snap.repo_id, "repo_path": snap.path, "repo_url": snap.url,
                           "commit": c.hash, "parent": c.parents[0] if c.parents else None,
                           "generator": "commit_history", "date": c.committer_date.isoformat()},
            }
            test_cmd = snap.options.get("test_cmd")
            verifier = {"type": "tests", "test_cmd": test_cmd} if (test_mods and test_cmd) else None
            if "code_edit" in self.tasks:
                yield Sample(kind="code_edit", problem=msg, reference=diff, verifier=verifier,
                             **copy.deepcopy(base))
            if "commit_message" in self.tasks:
                yield Sample(kind="commit_message", problem=diff, reference=msg, **copy.deepcopy(base))
            count += 1
