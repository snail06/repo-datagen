from datagen.core.schema import Sample
from datagen.quality.instruction import assess_instruction, instruction_features


def make(problem, path="src/secret_module.py", symbol="secret_module"):
    return Sample(kind="bug_fix", problem=problem, reference="",
                  context={"buggy_files": {path: "def secret_module():\n    return 1\n"}},
                  labels={"commit_evidence": {"changed_symbols": {path: [symbol]},
                                              "changed_test_symbols": {}}})


def test_good_instruction():
    problem = ("用户报告：在结算时输入等于门槛的金额，系统没有给出应有的优惠。"
               "期望行为是达到门槛即享受折扣，而不是必须大于门槛；请修复并保持其他行为一致。")
    assert assess_instruction(problem, make(problem), min_chars=40) == []


def test_leak_by_symbol_and_file():
    problem = "请修复 secret_module 中返回值的计算错误，期望结果为 2。"
    errors = assess_instruction(problem, make(problem), min_chars=10)
    assert any(item.startswith("instruction_leaks") for item in errors)


def test_diff_marker_and_hash():
    problem = "修复问题，期望通过。\n```diff\ndiff --git a/x b/x\n@@ -1 +1 @@\n```\n提交 1234567"
    errors = assess_instruction(problem, make(problem), min_chars=10)
    assert "instruction_contains_diff" in errors
    assert "instruction_contains_commit_hash" in errors


def test_too_short_and_missing_expected():
    errors = assess_instruction("修一下", make("修一下"), min_chars=40, require_expected=True)
    assert "instruction_too_short" in errors
    assert "instruction_missing_expected_behavior" in errors


def test_features():
    features = instruction_features("期望修复 secret_module 的问题", make("期望修复 secret_module 的问题"))
    assert features["expected_behavior"] is True
    assert "secret_module" in features["leaks"]


def test_model_outage_keeps_statically_valid_sample(tmp_path):
    from datagen.core.context import Context
    from datagen.processors.workbench_quality import WorkbenchQuality
    sample = make("用户期望修复结算边界，但只描述现象。")
    proc = WorkbenchQuality(Context(workdir=tmp_path))
    proc.complete(sample, "service_error")
    assert sample.alive
    assert sample.labels["instruction_quality"]["fallback"] is True
