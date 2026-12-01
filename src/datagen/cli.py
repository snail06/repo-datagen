"""命令行入口：
  datagen run configs/sft_commits.yaml
  datagen plugins
  datagen validate-harbor outputs/xxx/export/harbor
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="datagen")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="按配置运行流水线")
    r.add_argument("config")
    r.add_argument("--no-resume", action="store_true", help="忽略已有 checkpoint 从头运行")
    sub.add_parser("plugins", help="列出已注册插件")
    v = sub.add_parser("validate-harbor", help="校验 Harbor 任务目录")
    v.add_argument("path")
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
        dirs = [root] if (root / "task.toml").exists() else [p for p in root.iterdir() if (p / "task.toml").exists()]
        bad = {d.name: e for d in dirs if (e := validate_task_dir(d))}
        print(f"共 {len(dirs)} 个任务，{len(bad)} 个不合格")
        for k, e in bad.items():
            print(f"  {k}: {e}")
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
