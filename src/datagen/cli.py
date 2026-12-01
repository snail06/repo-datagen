"""命令行入口：
  datagen run configs/sft_commits.yaml
  datagen plugins
  datagen validate-harbor outputs/xxx/export/harbor
  datagen verify outputs/xxx/export/harbor_candidates
  datagen screen outputs/xxx/export/harbor_candidates --solver llm_patch --k 3
  datagen stats outputs/xxx
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _tasks(root: Path) -> list[Path]:
    return [root] if (root / "task.toml").is_file() else \
        sorted(path for path in root.iterdir() if (path / "task.toml").is_file())


def _existing_sample(task: Path):
    from datagen.core.schema import Sample
    from datagen.evidence.classify import source_files

    problem = ""
    instruction = task / "instruction.md"
    if instruction.is_file():
        problem = instruction.read_text("utf-8", "ignore")[:4000]
    reference = ""
    fix = task / "solution" / "fix.patch"
    if fix.is_file():
        reference = fix.read_text("utf-8", "ignore")
    repo = task / "environment" / "repo"
    files = {}
    if repo.is_dir():
        for path in source_files(repo, limit=40):
            try:
                text = path.read_text("utf-8", "ignore")
            except OSError:
                continue
            if len(text) <= 60_000:
                files[path.relative_to(repo).as_posix()] = text
    return Sample(kind="bug_fix", problem=problem or "Fix the repository task.",
                  reference=reference, context={"buggy_files": files},
                  source={"repo": task.name, "commit": "existing"}, labels={})


def _verify(args) -> int:
    from datagen.core.schema import Sample
    from datagen.evidence.gate import EvidenceGate
    from datagen.evidence.trial import DockerTrialRunner

    root = Path(args.path)
    runner = DockerTrialRunner(network=args.network, cpus=args.cpus, memory=args.memory)
    gate = EvidenceGate(runner, trials=args.trials, timeout=args.timeout,
                        canaries=not args.no_canaries, allow_external=args.allow_external,
                        min_valid=args.trials)
    rows = []
    for task in _tasks(root):
        sample = _existing_sample(task)
        fix = task / "solution" / "fix.patch"
        if fix.is_file() and not sample.reference:
            sample.reference = fix.read_text("utf-8", "ignore")
        result = gate.run(task, sample)
        rows.append({"name": task.name, "status": result.status, "reason": result.reason,
                     "f2p": result.f2p, "p2p": result.p2p, "image": result.image})
    summary = {"num_tasks": len(rows), "verified": sum(row["status"] == "verified" for row in rows),
               "tasks": rows}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(summary, ensure_ascii=False, indent=2), "utf-8")
    return 0 if summary["verified"] == summary["num_tasks"] and rows else 1


def _screen(args) -> int:
    from datagen.core.context import Context
    from datagen.evidence.trial import DockerTrialRunner
    from datagen.screening.screen import DifficultyScreen
    from datagen.screening.solvers import CommandSolver, LLMPatchSolver

    root = Path(args.path)
    workdir = Path(args.workdir or (root.parent / "screening"))
    if args.solver == "command":
        if not args.command:
            raise SystemExit("--command is required for the command solver")
        solver = CommandSolver(args.command, timeout=args.timeout)
    else:
        if not args.model:
            raise SystemExit("--model is required for the llm_patch solver")
        ctx = Context(workdir=workdir, llm_specs={"solver": {
            "model": args.model, "base_url": args.base_url,
            "api_key_env": args.api_key_env, "timeout": args.timeout}})
        solver = LLMPatchSolver(ctx, llm_name="solver", temperature=args.temperature)
    screen = DifficultyScreen(solver, runner=DockerTrialRunner(network=args.network),
                              k=args.k, min_valid=1, max_tasks=args.max_tasks,
                              timeout=args.timeout, workdir=workdir)
    rows = []
    for task in _tasks(root):
        sample = _existing_sample(task)
        result = screen.run(task, sample)
        rows.append({"name": task.name, **{key: result.get(key) for key in
                     ("level", "pass_rate", "passes", "k", "valid", "infra_errors",
                      "ci_low", "ci_high", "policy", "reason")}})
    summary = {"num_tasks": len(rows), "tasks": rows}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(summary, ensure_ascii=False, indent=2), "utf-8")
    return 0


def _stats(args) -> int:
    root = Path(args.path)
    for name in ("stats.json", "report.json"):
        path = root / name
        if path.is_file():
            data = json.loads(path.read_text("utf-8"))
            print(json.dumps(data.get("stats", data), ensure_ascii=False, indent=2))
            return 0
    raise SystemExit(f"未找到 {root}/stats.json 或 report.json")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="datagen")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="按配置运行流水线")
    r.add_argument("config")
    r.add_argument("--no-resume", action="store_true", help="忽略已有 checkpoint 从头运行")
    sub.add_parser("plugins", help="列出已注册插件")
    v = sub.add_parser("validate-harbor", help="校验 Harbor 任务目录")
    v.add_argument("path")

    ver = sub.add_parser("verify", help="对已有 Harbor 任务跑 Docker 证据门禁")
    ver.add_argument("path")
    ver.add_argument("--trials", type=int, default=2)
    ver.add_argument("--timeout", type=int, default=600)
    ver.add_argument("--network", default="none")
    ver.add_argument("--cpus", default="2")
    ver.add_argument("--memory", default="4g")
    ver.add_argument("--allow-external", action="store_true")
    ver.add_argument("--no-canaries", action="store_true")
    ver.add_argument("--out")

    scr = sub.add_parser("screen", help="对已有 Harbor 任务做模型难度筛查")
    scr.add_argument("path")
    scr.add_argument("--solver", choices=("llm_patch", "command"), default="llm_patch")
    scr.add_argument("--k", type=int, default=3)
    scr.add_argument("--max-tasks", type=int, default=50)
    scr.add_argument("--model")
    scr.add_argument("--base-url", default="https://api.openai.com/v1")
    scr.add_argument("--api-key-env", default="OPENAI_API_KEY")
    scr.add_argument("--temperature", type=float, default=0.2)
    scr.add_argument("--command")
    scr.add_argument("--timeout", type=int, default=600)
    scr.add_argument("--network", default="none")
    scr.add_argument("--workdir")
    scr.add_argument("--out")

    st = sub.add_parser("stats", help="显示运行目录的统计")
    st.add_argument("path")

    args = ap.parse_args(argv)

    if args.cmd == "run":
        from datagen.core.pipeline import Pipeline, load_config
        cfg = load_config(args.config)
        if args.no_resume:
            cfg["resume"] = False
        report = Pipeline(cfg).run()
        print(json.dumps(report["drop_reasons"], ensure_ascii=False, indent=2))
    elif args.cmd == "plugins":
        import datagen.plugins  # noqa: F401
        from datagen.core.registry import available
        print(json.dumps(available(), indent=2))
    elif args.cmd == "validate-harbor":
        from datagen.exporters.harbor import validate_task_dir
        root = Path(args.path)
        dirs = _tasks(root)
        bad = {d.name: e for d in dirs if (e := validate_task_dir(d))}
        print(f"共 {len(dirs)} 个任务，{len(bad)} 个不合格")
        for k, e in bad.items():
            print(f"  {k}: {e}")
        return 1 if bad else 0
    elif args.cmd == "verify":
        return _verify(args)
    elif args.cmd == "screen":
        return _screen(args)
    elif args.cmd == "stats":
        return _stats(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
