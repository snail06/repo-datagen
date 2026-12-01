"""Standalone per-test observation and verifier for generated Harbor tasks."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path


def record(outcomes, test_id, status):
    old = outcomes.get(test_id)
    priority = {"pass": 0, "skip": 1, "fail": 2, "error": 3}
    if old is None or priority[status] > priority[old]:
        outcomes[test_id] = status


def run_unittest(workspace, outcomes, targets=()):
    class Result(unittest.TextTestResult):
        def stopTest(self, case):
            module = sys.modules.get(type(case).__module__)
            file = getattr(module, "__file__", None)
            if not file or not Path(file).resolve().is_relative_to(workspace):
                record(outcomes, str(case), "error")
                return super().stopTest(case)
            rel = Path(file).resolve().relative_to(workspace).as_posix()
            status = "pass"
            if any(test is case for test, _ in self.errors):
                status = "error"
            elif any(test is case or getattr(test, "test_case", None) is case for test, _ in self.failures):
                status = "fail"
            elif any(getattr(test, "test_case", None) is case for test, _ in self.errors):
                status = "error"
            elif any(test is case or getattr(test, "test_case", None) is case
                     for test, _ in self.skipped + self.expectedFailures):
                status = "skip"
            elif case in self.unexpectedSuccesses:
                status = "error"
            record(outcomes, f"{rel}::{case.id()}", status)
            super().stopTest(case)

    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    selected = [target for target in targets if (workspace / target).is_file()]
    if selected:
        for target in selected:
            path = workspace / target
            suite.addTests(loader.discover(str(path.parent), pattern=path.name,
                                           top_level_dir=str(workspace)))
    else:
        suite = loader.discover(str(workspace))
    result = unittest.TextTestRunner(resultclass=Result, verbosity=2).run(suite)
    if loader.errors or result.errors or result.unexpectedSuccesses:
        return 2
    return 0 if result.wasSuccessful() else 1


def run_pytest(workspace, outcomes, targets=()):
    import pytest

    class Recorder:
        def pytest_runtest_logreport(self, report):
            if report.failed and report.when != "call":
                record(outcomes, report.nodeid, "error")
            elif report.skipped or getattr(report, "wasxfail", False):
                record(outcomes, report.nodeid, "skip" if not report.failed else "error")
            elif report.when == "call":
                record(outcomes, report.nodeid, "fail" if report.failed else "pass")

    selected = [target for target in targets if (workspace / target).is_file()]
    return int(pytest.main(["-q", "--rootdir", str(workspace), *selected], plugins=[Recorder()]))


def run_node(workspace, outcomes, targets, import_map):
    env = os.environ.copy()
    loader = "/opt/deps/node_modules/tsx/dist/loader.mjs"
    if os.path.exists(loader):
        env["NODE_OPTIONS"] = f"--import {loader}"
    tsconfig = workspace / ("server/tsconfig.json" if any(target.startswith("server/") for target in targets)
                            else "tsconfig.json")
    if tsconfig.is_file():
        env["TSX_TSCONFIG_PATH"] = str(tsconfig)
    try:
        observed = subprocess.run(["node", str(Path(__file__).with_name("node_test_observer.mjs")), *targets],
                                  cwd=workspace, input=json.dumps(import_map), capture_output=True,
                                  text=True, encoding="utf-8", timeout=180, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return 2
    if observed.returncode:
        return 2
    try:
        result = json.loads(observed.stdout.splitlines()[-1])
    except (IndexError, ValueError):
        return 2
    outcomes.update(result["outcomes"])
    if result["errors"] or "error" in outcomes.values():
        return 2
    return int("fail" in outcomes.values())


def verify(spec, workspace, directory):
    workspace = workspace.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    reward = directory / "reward.txt"
    reward.unlink(missing_ok=True)
    (directory / "reward.json").unlink(missing_ok=True)
    sys.path.insert(0, str(workspace))
    expected = set(spec["required_modules"])
    outcomes = {}
    if spec["runner"] == "node-native":
        code = run_node(workspace, outcomes, sorted(expected), spec.get("import_map", {}))
    else:
        code = {"unittest": run_unittest, "pytest": run_pytest}[spec["runner"]](
            workspace, outcomes, sorted(expected))
    executed = {name.split("::", 1)[0] for name, status in outcomes.items() if status in ("pass", "fail")}
    missing = expected - executed
    valid = bool(expected and not missing and code in (0, 1) and "error" not in outcomes.values())
    details = {"schema": 1, "valid": valid, "runner_exit": code, "missing_modules": sorted(missing),
               "outcomes": outcomes}
    f2p, p2p = spec.get("fail_to_pass"), spec.get("pass_to_pass")
    if f2p and p2p:
        def passed(ids):
            return sum(outcomes.get(test) == "pass" for test in ids) / len(ids)
        details["f2p_rate"] = passed(f2p) if valid else 0.0
        details["p2p_rate"] = passed(p2p) if valid else 0.0
        score = details["f2p_rate"] * details["p2p_rate"]
        details["resolved"] = score == 1
    else:
        score = int(code == 0)
    (directory / "test-outcomes.json").write_text(json.dumps(details, sort_keys=True), "utf-8")
    if not valid:
        return 2
    temp = reward.with_suffix(".tmp")
    temp.write_text(f"{score}\n", "ascii")
    os.replace(temp, reward)
    return 0


if __name__ == "__main__":
    config = json.loads(Path(__file__).with_name("verification.json").read_text("utf-8"))
    sys.exit(verify(config, Path.cwd(), Path("/logs/verifier")))
