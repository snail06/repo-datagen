"""bug 注入（SWE-smith 思路）：在能通过测试的代码上让 LLM 引入隐蔽缺陷，产出“修 bug”任务。

生成后必须经过 grading_check：注入后测试应失败、应用参考补丁后应通过，否则淘汰。
当前实现用 Python ast 选取函数；多语言版本可替换为 tree-sitter。
"""
from __future__ import annotations

import ast
import difflib
import json
import random
import re
import textwrap
from pathlib import Path
from typing import Iterator

from datagen.core.base import Generator
from datagen.core.registry import register
from datagen.core.schema import RepoSnapshot, Sample
from datagen.core.utils import git
from datagen.sources.git_repo import is_test_path

PROMPT = """你是一个测试数据构造助手。请在下面的函数中引入一个隐蔽但会导致错误行为的 bug（例如边界条件、运算符、
返回值、遗漏分支），不要添加注释暗示 bug 的位置，不要改变函数签名。
然后以用户视角写一段问题描述（描述现象，不要透露修复方法）。
只输出 JSON：{{"buggy_code": "...完整函数...", "issue": "..."}}

文件：{path}
```python
{code}
```"""


@register("generator", "bug_injection")
class BugInjectionGenerator(Generator):
    def __init__(self, ctx, llm: str = "generator", max_per_repo: int = 50, test_cmd: str | None = None,
                 min_lines: int = 5, max_lines: int = 60, temperature: float = 0.8):
        super().__init__(ctx)
        self.llm_name = llm
        self.max_per_repo = max_per_repo
        self.test_cmd = test_cmd
        self.min_lines, self.max_lines = min_lines, max_lines
        self.temperature = temperature

    def _candidates(self, snap: RepoSnapshot) -> list[tuple[str, int, int, str]]:
        out = []
        for rel in git(snap.path, "ls-files", "*.py").splitlines():
            if is_test_path(rel):
                continue
            src = (Path(snap.path) / rel).read_text("utf-8", "ignore")
            try:
                tree = ast.parse(src)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.end_lineno:
                    n = node.end_lineno - node.lineno + 1
                    if self.min_lines <= n <= self.max_lines:
                        out.append((rel, node.lineno, node.end_lineno, node.name))
        random.Random(snap.commit).shuffle(out)
        return out

    def generate(self, snap: RepoSnapshot) -> Iterator[Sample]:
        llm = self.ctx.llm(self.llm_name)
        made = 0
        for rel, start, end, fname in self._candidates(snap):
            if made >= self.max_per_repo:
                break
            lines = (Path(snap.path) / rel).read_text("utf-8", "ignore").splitlines(keepends=True)
            original = "".join(lines[start - 1:end])
            raw = llm.chat([{"role": "user", "content": PROMPT.format(path=rel, code=original)}],
                           temperature=self.temperature)[0]["content"]
            m = re.search(r"\{.*\}", raw, re.S)
            if not m:
                continue
            try:
                obj = json.loads(m.group(0))
                buggy = obj["buggy_code"].rstrip("\n") + "\n"
                ast.parse(textwrap.dedent(buggy))
            except Exception:  # noqa: BLE001
                continue
            if buggy.strip() == original.strip():
                continue
            buggy_file = "".join(lines[:start - 1]) + buggy + "".join(lines[end:])
            fixed_file = "".join(lines)
            fix_patch = "".join(difflib.unified_diff(buggy_file.splitlines(keepends=True),
                                                     fixed_file.splitlines(keepends=True),
                                                     fromfile=f"a/{rel}", tofile=f"b/{rel}"))
            made += 1
            yield Sample(
                kind="bug_fix", problem=obj.get("issue", "").strip(), reference=fix_patch,
                context={"buggy_files": {rel: buggy_file}, "function": fname},
                verifier={"type": "tests", "test_cmd": snap.options.get("test_cmd") or self.test_cmd},
                source={"repo": snap.repo_id, "repo_path": snap.path, "repo_url": snap.url,
                        "commit": snap.commit, "generator": "bug_injection", "llm": llm.model},
            )
