import json
from pathlib import Path

from datagen.evidence.outcomes import (compare_outcomes, failure_reason,
                                       freeze_spec, stable_outcomes)


class Run:
    def __init__(self, outcomes, valid=True, infra_error=None):
        self.outcomes = outcomes
        self.valid = valid
        self.infra_error = infra_error


def test_stable_and_compare():
    nop = [Run({"tests/test_a.py::a": "fail", "tests/test_a.py::b": "pass"}),
           Run({"tests/test_a.py::a": "fail", "tests/test_a.py::b": "pass"})]
    oracle = [Run({"tests/test_a.py::a": "pass", "tests/test_a.py::b": "pass"}),
              Run({"tests/test_a.py::a": "pass", "tests/test_a.py::b": "pass"})]
    before, after = stable_outcomes(nop), stable_outcomes(oracle)
    result = compare_outcomes(before, after, {"tests/test_a.py"}, require_p2p=True)
    assert result == {"fail_to_pass": ["tests/test_a.py::a"],
                      "pass_to_pass": ["tests/test_a.py::b"]}


def test_flaky_rejected():
    runs = [Run({"a": "fail"}), Run({"a": "pass"})]
    assert stable_outcomes(runs) is None


def test_error_status_rejected():
    assert stable_outcomes([Run({"a": "error"})]) is None


def test_no_p2p_rejected():
    assert compare_outcomes({"a": "fail"}, {"a": "pass"}, None, require_p2p=True) is None
    assert compare_outcomes({"a": "fail"}, {"a": "pass"}, None, require_p2p=False)


def test_skip_is_not_p2p():
    assert compare_outcomes({"a": "skip", "b": "fail"}, {"a": "skip", "b": "pass"},
                            None, require_p2p=False) == {"fail_to_pass": ["b"], "pass_to_pass": []}


def test_f2p_must_come_from_changed_module():
    assert compare_outcomes({"other.py::x": "fail"}, {"other.py::x": "pass"},
                            {"test_a.py"}) is None


def test_failure_reason():
    assert failure_reason({"a": "pass"}, {"a": "pass"}, None) == "no_fail_to_pass"


def test_freeze_spec(tmp_path):
    task = tmp_path / "task"
    (task / "tests").mkdir(parents=True)
    (task / "tests/verification.json").write_text(json.dumps({"evidence_version": 1,
                                                              "required_modules": ["tests/test_a.py"]}))
    spec = freeze_spec(task, ["tests/test_a.py::x"], ["tests/test_a.py::y"])
    assert spec["evidence_version"] == 2
    assert json.loads((task / "tests/verification.json").read_text())["fail_to_pass"]
