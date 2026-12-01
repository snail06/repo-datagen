"""统一中间表示：所有生成器的输出、所有处理器和导出器的输入。

新增数据类型（如推理类）时尽量复用这些字段，特有信息放在 context / labels 里。
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class RepoSnapshot:
    """一个仓库在某个 commit 上的快照，生成器只读快照，不直接碰原始仓库。"""
    repo_id: str
    path: str
    commit: str
    url: str | None = None
    profile: dict[str, Any] = field(default_factory=dict)   # 语言分布、测试框架等画像
    options: dict[str, Any] = field(default_factory=dict)   # 仓库级配置，如 test_cmd


@dataclass
class Trajectory:
    """一次模型作答（单轮回答或多轮 Agent 轨迹），是蒸馏数据的核心载体。"""
    messages: list[dict[str, Any]]
    model: str
    reward: float | None = None          # 验证器打分，None 表示未验证
    reasoning: str | None = None         # 思维链（教师模型返回的 reasoning_content）
    logprobs: Any | None = None          # 可选：top-k logprobs，供 logit 蒸馏
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Sample:
    kind: str                                  # code_edit / commit_message / bug_fix / math ...
    problem: str                               # 任务描述或问题
    context: dict[str, Any] = field(default_factory=dict)    # 文件内容、diff、buggy 文件等
    reference: str | None = None               # 参考答案 / 参考补丁
    verifier: dict[str, Any] | None = None     # 判分方式，如 {"type": "tests", "test_cmd": "pytest"}
    trajectories: list[Trajectory] = field(default_factory=list)
    source: dict[str, Any] = field(default_factory=dict)     # 追溯信息：repo、commit、generator
    labels: dict[str, Any] = field(default_factory=dict)     # 质量分、难度、通过率等
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    dropped: str | None = None                 # 淘汰原因，形如 "stage:reason"

    @property
    def alive(self) -> bool:
        return self.dropped is None

    def drop(self, reason: str) -> "Sample":
        if self.dropped is None:
            self.dropped = reason
        return self

    def text(self) -> str:
        return f"{self.problem}\n{self.reference or ''}"

    def fingerprint(self) -> str:
        return hashlib.sha256(self.text().encode("utf-8", "ignore")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Sample":
        d = dict(d)
        d["trajectories"] = [Trajectory(**t) for t in d.get("trajectories", [])]
        return cls(**d)


@dataclass
class VerifyResult:
    passed: bool
    score: float
    log: str = ""
