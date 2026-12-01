"""验证器：统一接口 verify(sample, candidate) -> VerifyResult。新增数据类型只需新增实现。"""
from __future__ import annotations

import re

from datagen.core.base import Verifier
from datagen.core.registry import register
from datagen.core.schema import Sample, VerifyResult
from datagen.sandbox.workspace import prepare_workspace

DIFF_BLOCK = re.compile(r"```(?:diff|patch)?\n(.*?)```", re.S)


def extract_patch(text: str) -> str:
    m = DIFF_BLOCK.search(text)
    return (m.group(1) if m else text).strip() + "\n"


@register("verifier", "tests")
class TestExecVerifier(Verifier):
    """在沙箱中应用候选补丁并运行测试。"""

    def __init__(self, ctx, test_cmd: str, image: str = "python:3.11-slim", setup_cmd: str | None = None):
        super().__init__(ctx)
        self.test_cmd, self.image, self.setup_cmd = test_cmd, image, setup_cmd

    def verify(self, sample: Sample, candidate: str) -> VerifyResult:
        with prepare_workspace(sample) as ws:
            (ws / ".cand.patch").write_text(extract_patch(candidate), "utf-8")
            script = " && ".join(filter(None, [self.setup_cmd, "git apply --unidiff-zero .cand.patch", self.test_cmd]))
            code, out = self.ctx.sandbox.run(self.image, script, mounts={str(ws): "/workspace"})
        return VerifyResult(passed=code == 0, score=1.0 if code == 0 else 0.0, log=out[-2000:])


def _final_answer(text: str) -> str:
    m = re.findall(r"\\boxed\{([^{}]*)\}", text)
    if m:
        return m[-1].strip()
    lines = [l for l in text.strip().splitlines() if l.strip()]
    return lines[-1].strip() if lines else ""


@register("verifier", "exact_match")
class ExactMatchVerifier(Verifier):
    def __init__(self, ctx, normalize: bool = True):
        super().__init__(ctx)
        self.normalize = normalize

    def verify(self, sample: Sample, candidate: str) -> VerifyResult:
        a, b = _final_answer(candidate), (sample.reference or "").strip()
        if self.normalize:
            a, b = re.sub(r"\s+", "", a).lower(), re.sub(r"\s+", "", b).lower()
        ok = a == b
        return VerifyResult(passed=ok, score=float(ok))


@register("verifier", "math")
class MathVerifier(Verifier):
    """数学等价判定：优先使用 math-verify，其次 sympy，最后退化为字符串比较。"""

    def verify(self, sample: Sample, candidate: str) -> VerifyResult:
        ans, ref = _final_answer(candidate), (sample.reference or "").strip()
        try:
            from math_verify import parse, verify
            ok = bool(verify(parse(f"${ref}$"), parse(f"${ans}$")))
        except ImportError:
            try:
                import sympy
                ok = sympy.simplify(sympy.sympify(ans) - sympy.sympify(ref)) == 0
            except Exception:  # noqa: BLE001
                ok = ans.replace(" ", "") == ref.replace(" ", "")
        return VerifyResult(passed=ok, score=float(ok))
