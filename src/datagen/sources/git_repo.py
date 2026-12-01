"""本地 / 远程 git 仓库接入：克隆缓存、固定 commit、仓库画像。"""
from __future__ import annotations

import hashlib
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

from datagen.core.base import Source
from datagen.core.registry import register
from datagen.core.schema import RepoSnapshot
from datagen.core.utils import git

LANG_BY_EXT = {".py": "python", ".js": "javascript", ".ts": "typescript", ".go": "go", ".rs": "rust",
               ".java": "java", ".c": "c", ".cc": "cpp", ".cpp": "cpp", ".h": "c", ".rb": "ruby", ".php": "php"}
BUILD_FILES = {"pyproject.toml": "python", "setup.py": "python", "package.json": "node", "go.mod": "go",
               "Cargo.toml": "rust", "pom.xml": "maven", "build.gradle": "gradle", "Makefile": "make"}


def profile_repo(path: str | Path, commit: str | None = None) -> dict[str, Any]:
    """仓库画像：决定该仓库能否进入 Harbor 线（是否有测试、构建系统）。"""
    files = (git(path, "ls-tree", "-r", "--name-only", "-z", commit).strip("\0").split("\0")
             if commit else git(path, "ls-files").splitlines())
    files = [name for name in files if name]
    langs = Counter(LANG_BY_EXT[Path(f).suffix] for f in files if Path(f).suffix in LANG_BY_EXT)
    names = {Path(f).name for f in files}
    test_files = [f for f in files if is_test_path(f)]
    return {
        "num_files": len(files),
        "languages": dict(langs.most_common()),
        "build_systems": sorted({v for k, v in BUILD_FILES.items() if k in names}),
        "num_test_files": len(test_files),
        "has_tests": bool(test_files),
        "has_dockerfile": "Dockerfile" in names,
    }


def is_test_path(p: str) -> bool:
    p = p.lower()
    name = Path(p).name
    return ("/tests/" in f"/{p}" or "/test/" in f"/{p}" or name.startswith("test_")
            or name.endswith(("_test.py", "_test.go", ".test.js", ".test.ts", ".spec.ts")))


@register("source", "git")
class GitRepoSource(Source):
    """repos: [{path: 本地路径} 或 {url: 远程地址, ref: 分支/tag/commit, name:, test_cmd:, ...}]"""

    def __init__(self, ctx, repos: list[dict[str, Any]], cache_dir: str | None = None):
        super().__init__(ctx)
        self.repos = repos
        self.cache_dir = Path(cache_dir) if cache_dir else ctx.workdir / "repo_cache"

    def _clone(self, url: str) -> Path:
        dest = self.cache_dir / hashlib.sha1(url.encode()).hexdigest()[:16]
        if dest.exists():
            git(dest, "fetch", "--all", "--tags", "--prune")
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            git(self.cache_dir, "clone", "--filter=blob:none", url, str(dest))
        return dest

    def snapshots(self) -> Iterator[RepoSnapshot]:
        for r in self.repos:
            path = Path(r["path"]).resolve() if r.get("path") else self._clone(r["url"])
            commit = git(path, "rev-parse", r.get("ref", "HEAD"))
            options = {k: v for k, v in r.items() if k not in ("path", "url", "ref", "name")}
            default_name = r["url"].rstrip("/").split("/")[-1].removesuffix(".git") if r.get("url") else path.name
            yield RepoSnapshot(repo_id=r.get("name") or default_name, path=str(path), commit=commit,
                               url=r.get("url"), profile=profile_repo(path, commit), options=options)
