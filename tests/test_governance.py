from datagen.core.context import Context
from datagen.core.schema import Sample
from datagen.processors.governance import (FileFunctionDedup,
                                           InstructionJaccardDedup, TimeSplit)


def mutation(sample_id, path="src/x.py", function="f", commit="a" * 40, problem="修复计算错误"):
    return Sample(id=sample_id, kind="bug_fix", problem=problem, reference="",
                  context={"buggy_files": {path: "def f():\n    return 1\n"}, "function": function},
                  source={"repo": "demo", "commit": commit, "generator": "workbench_mutations"})


def test_file_function_dedup(tmp_path):
    ctx = Context(workdir=tmp_path)
    a = mutation("1")
    b = mutation("2")
    c = mutation("3", function="g")
    FileFunctionDedup(ctx).process([a, b, c])
    assert a.alive
    assert b.dropped == "dedup:file_function"
    assert c.dropped == "dedup:file_quota"


def test_instruction_jaccard(tmp_path):
    ctx = Context(workdir=tmp_path)
    text = "用户报告结算金额等于门槛时没有优惠，期望达到门槛即享受折扣并保持其他行为一致"
    a = mutation("1", problem=text)
    b = mutation("2", function="g", problem=text)
    InstructionJaccardDedup(ctx, threshold=0.8).process([a, b])
    assert a.alive and b.dropped == "dedup:instruction_near_duplicate"


def test_time_split(tmp_path):
    ctx = Context(workdir=tmp_path)
    old = mutation("1")
    old.source["date"] = "2020-01-01T00:00:00+00:00"
    new = mutation("2", function="g")
    new.source["date"] = "2030-01-01T00:00:00+00:00"
    TimeSplit(ctx, split_date="2025-01-01").process([old, new])
    assert old.labels["split"] == "train"
    assert new.labels["split"] == "eval"
