"""基础清洗：长度、空内容、密钥/PII、语法可解析。都是规则型，几乎零成本，放在流水线最前面。"""
from __future__ import annotations

import ast
import json
import re

from datagen.core.base import Processor
from datagen.core.registry import register
from datagen.core.schema import Sample


@register("processor", "length_filter")
class LengthFilter(Processor):
    """按字符数过滤；配置 tokenizer 时按目标模型 token 数过滤（需安装 transformers）。"""

    def __init__(self, ctx, min_chars: int = 10, max_chars: int = 60000,
                 tokenizer: str | None = None, max_tokens: int | None = None):
        super().__init__(ctx)
        self.min_chars, self.max_chars, self.max_tokens = min_chars, max_chars, max_tokens
        self.tok = None
        if tokenizer:
            from transformers import AutoTokenizer
            self.tok = AutoTokenizer.from_pretrained(tokenizer)

    def process_one(self, s: Sample) -> None:
        text = s.text()
        if not s.problem.strip() or not (s.reference or s.trajectories):
            s.drop("length:empty")
        elif len(text) < self.min_chars:
            s.drop("length:too_short")
        elif len(text) > self.max_chars:
            s.drop("length:too_long")
        elif self.tok and self.max_tokens:
            n = len(self.tok(text)["input_ids"])
            s.labels["num_tokens"] = n
            if n > self.max_tokens:
                s.drop("length:too_many_tokens")


SECRET_PATTERNS = {
    "aws_key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "github_token": re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"),
    "generic_secret": re.compile(r"(?i)(api[_-]?key|secret|password|token)\s*[:=]\s*['\"][^'\"\s]{12,}['\"]"),
}
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


@register("processor", "secret_filter")
class SecretFilter(Processor):
    """命中密钥直接淘汰；邮箱等 PII 默认脱敏。生产环境建议再接 gitleaks / detect-secrets。"""

    def __init__(self, ctx, mask_email: bool = True):
        super().__init__(ctx)
        self.mask_email = mask_email

    def process_one(self, s: Sample) -> None:
        text = "\n".join((s.text(), json.dumps(s.context, ensure_ascii=False),
                          json.dumps([t.messages for t in s.trajectories], ensure_ascii=False)))
        for name, pat in SECRET_PATTERNS.items():
            if pat.search(text):
                s.drop(f"secret:{name}")
                return
        if self.mask_email:
            s.problem = EMAIL.sub("<EMAIL>", s.problem)
            if s.reference:
                s.reference = EMAIL.sub("<EMAIL>", s.reference)


@register("processor", "python_syntax_check")
class PythonSyntaxCheck(Processor):
    """检查 buggy / 原始 Python 文件可解析。其他语言可换成 tree-sitter 解析。"""

    def process_one(self, s: Sample) -> None:
        files = {**s.context.get("files", {}), **s.context.get("buggy_files", {})}
        for path, code in files.items():
            if path.endswith(".py"):
                try:
                    ast.parse(code)
                except SyntaxError:
                    s.drop("syntax:unparsable")
                    return
