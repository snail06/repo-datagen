"""Classify test environments and derive an install command for task images."""
from __future__ import annotations

import re
from pathlib import Path

UI = re.compile(r"\b(?:jsdom|@testing-library|playwright|puppeteer|selenium|cypress|"
                r"webdriver|@vue/test-utils|react-dom/test-utils)\b|\.tsx\b", re.I)
DB = re.compile(r"\b(?:psycopg2?|asyncpg|pymysql|mysql\.connector|pymongo|motor|redis|"
                r"sqlalchemy|create_engine|DATABASE_URL|SQLALCHEMY_DATABASE_URI|"
                r"postgres(?:ql)?://|mysql://|mongodb://)\b", re.I)
NETWORK = re.compile(r"\b(?:requests\.(?:get|post|put|delete)|httpx\.|aiohttp|urllib\.request|"
                     r"fetch\(|localhost:\d+|127\.0\.0\.1:\d+|socket\.connect)\b", re.I)
EXTERNAL = re.compile(r"\b(?:testcontainers|docker-compose|SERVICE_[A-Z_]+|"
                      r"CONNECT_[A-Z_]+|KAFKA_BROKER|RABBITMQ_URL|REDIS_URL)\b", re.I)
SOURCE_EXTENSIONS = {".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
                     ".go", ".rs", ".java", ".kt", ".c", ".cc", ".cpp", ".h", ".hpp", ".cs"}
TEST_NAME = re.compile(r"(^test_|_test$|(?:[._-](?:test|spec|e2e))$|(?:Test|Tests|Spec)$)")


def classify_test_environment(test_texts: dict[str, str]) -> set[str]:
    """Return blocking environment flags: ui, db, network, external."""
    flags: set[str] = set()
    for path, text in test_texts.items():
        if UI.search(text) or Path(path).suffix.lower() == ".tsx":
            flags.add("ui")
        if DB.search(text):
            flags.add("db")
        if NETWORK.search(text):
            flags.add("network")
        if EXTERNAL.search(text):
            flags.add("external")
    return flags


def blocking_flags(flags: set[str], allow_external: bool) -> set[str]:
    if allow_external:
        return set()
    return flags & {"ui", "db", "network", "external"}


def dependency_install(repo_dir: Path, mode: str | bool | None) -> str | None:
    """Return a Dockerfile ``RUN`` command for repo dependencies.

    ``mode`` may be ``None``/``"none"`` (no install), ``"auto"`` (detect common
    Python projects), or an explicit shell command.
    """
    if mode in (None, False, "none", ""):
        return None
    if isinstance(mode, str) and mode != "auto":
        return mode
    repo_dir = Path(repo_dir)
    if (repo_dir / "pyproject.toml").is_file() or (repo_dir / "setup.py").is_file():
        return "pip install --no-cache-dir -e ."
    if (repo_dir / "requirements.txt").is_file():
        return "pip install --no-cache-dir -r requirements.txt"
    return None


def is_test_module(path: str) -> bool:
    name = Path(path)
    return bool(TEST_NAME.search(name.stem) or name.stem.lower() in {"test", "conftest", "tests"})


def source_files(repo_dir: Path, limit: int = 50) -> list[Path]:
    out = []
    for path in sorted(Path(repo_dir).rglob("*")):
        if len(out) >= limit:
            break
        if path.is_file() and path.suffix.lower() in SOURCE_EXTENSIONS and not is_test_module(str(path)):
            out.append(path)
    return out
