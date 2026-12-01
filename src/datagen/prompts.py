"""按样本类型构造对话。教师采样和 SFT 导出共用，保证训练时的 prompt 与蒸馏时一致。

新增数据类型时，在 BUILDERS 里加一个函数即可。
"""
from __future__ import annotations

from typing import Any, Callable

from datagen.core.schema import Sample

MAX_FILE_CHARS = 12000


def _files_block(files: dict[str, str], *, full=False) -> str:
    parts = []
    for path, code in files.items():
        shown = code if full else code[:MAX_FILE_CHARS]
        parts.append(f"### {path}\n```\n{shown}\n```")
    return "\n\n".join(parts)


def _code_edit(s: Sample) -> str:
    return (f"以下是仓库中的相关文件：\n\n{_files_block(s.context.get('files', {}), full=bool(s.labels.get('languages')))}\n\n"
            f"请按照下面的需求修改代码，并以 unified diff 格式输出补丁：\n{s.problem}")


def _commit_message(s: Sample) -> str:
    return f"请为下面的代码改动写一条简洁准确的 commit message：\n\n```diff\n{s.problem}\n```"


def _bug_fix(s: Sample) -> str:
    return (f"用户报告了以下问题：\n{s.problem}\n\n相关文件：\n\n"
            f"{_files_block(s.context.get('buggy_files', {}), full=bool(s.labels.get('languages')))}\n\n"
            "请定位并修复问题，以 unified diff 格式输出补丁。")


def _plain(s: Sample) -> str:
    return s.problem


BUILDERS: dict[str, Callable[[Sample], str]] = {
    "code_edit": _code_edit,
    "commit_message": _commit_message,
    "bug_fix": _bug_fix,
    "code_qa": _plain,
    "math": _plain,
    "reasoning": _plain,
}


def build_messages(s: Sample, system: str | None = None) -> list[dict[str, Any]]:
    user = BUILDERS.get(s.kind, _plain)(s)
    msgs: list[dict[str, Any]] = [{"role": "system", "content": system}] if system else []
    msgs.append({"role": "user", "content": user})
    return msgs
