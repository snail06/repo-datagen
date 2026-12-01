"""Conservative Node Harbor snapshots for self-contained behavioral tests."""
import posixpath
import re
from pathlib import PurePosixPath

from datagen.processors.basic import SECRET_PATTERNS

NODE_EXTENSIONS = {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"}
NODE_IMAGE = "node:24.12.0-bookworm-slim"
BUILTINS = {"assert", "assert/strict", "buffer", "events", "path", "path/posix", "path/win32",
            "querystring", "string_decoder", "test", "timers", "timers/promises", "url", "util"}
IMPORTS = re.compile(
    r"""\b(?:from\s*|import\s*(?:\(\s*)?|require\s*\(\s*)['"]([^'"\r\n]+)['"]"""
)
TYPE_ONLY = re.compile(
    r"""^[ \t]*(?:import|export)[ \t]+type[ \t]+(?:\{[^{}]*\}|[\w$]+)[ \t\r\n]+from[ \t]*['"][^'"\r\n]+['"]""",
    re.MULTILINE,
)
UNSUPPORTED = re.compile(r"""\b(?:require|import)\s*\(\s*(?!\s*['"])|\b(?:readFile(?:Sync)?|readdir(?:Sync)?|execSync|spawnSync|fetch)\s*\(""")


def node_test_targets(tests):
    return sorted(path for path, text in tests.items() if PurePosixPath(path).suffix in NODE_EXTENSIONS
                  and "node:test" in text and not UNSUPPORTED.search(text))


def plan_node_snapshot(snapshot, commit, parent, sources, tests, read_blob, tracked_paths):
    """Resolve explicit imports from base/fixed trees. Never execute repository code."""
    targets = node_test_targets(tests)
    if not targets:
        raise ValueError("node_no_behavioral_test")
    cache = {}
    tracked = {}

    def read(revision, path):
        key = (revision, path)
        if key not in cache:
            cache[key] = read_blob(snapshot, revision, path, 100_000)
        return cache[key]

    def tree(revision, target):
        pending, visited, blobs, resolutions = [target], set(), {}, {}
        while pending:
            file = pending.pop()
            if file in visited:
                continue
            visited.add(file)
            if len(visited) > 90:
                raise ValueError("node_scope_too_large")
            text = tests[file] if file in tests else read(revision, file)
            if text is None:
                raise ValueError("node_missing_dependency")
            if any(pattern.search(text) for pattern in SECRET_PATTERNS.values()):
                raise ValueError("snapshot_contains_possible_secret")
            if UNSUPPORTED.search(text):
                raise ValueError("node_unsupported_dynamic_dependency")
            if file not in tests:
                blobs[file] = text
            for name in IMPORTS.findall(TYPE_ONLY.sub("", text)):
                if name.removeprefix("node:") in BUILTINS:
                    continue
                if not name.startswith(("./", "../")):
                    raise ValueError("node_external_dependency")
                path = posixpath.normpath(posixpath.join(posixpath.dirname(file), name))
                if path.startswith("../") or "\\" in path or ":" in path:
                    raise ValueError("unsafe_snapshot_path")
                if PurePosixPath(path).suffix not in NODE_EXTENSIONS:
                    if PurePosixPath(path).suffix:
                        raise ValueError("node_unsupported_import")
                    if revision not in tracked:
                        tracked[revision] = tracked_paths(revision)
                    matches = {f"{base}{suffix}" for base in (path, f"{path}/index") for suffix in NODE_EXTENSIONS}
                    matches &= tracked[revision]
                    if len(matches) != 1:
                        raise ValueError("node_unsupported_import")
                    path = matches.pop()
                    resolutions[f"{file}::{name}"] = path
                pending.append(path)
        return blobs, resolutions

    failures = []
    for target in targets:
        try:
            before, base_map = tree(parent, target)
            after, fixed_map = tree(commit, target)
            if any(path != fixed_map[key] for key, path in base_map.items() if key in fixed_map):
                raise ValueError("node_unsupported_import")
            if not set(sources) <= before.keys() | after.keys():
                raise ValueError("node_no_import_of_changed_source")
            for file in sources:
                text = read(parent, file)
                if text is not None:
                    if any(pattern.search(text) for pattern in SECRET_PATTERNS.values()):
                        raise ValueError("snapshot_contains_possible_secret")
                    before[file] = text
            if sum(len(text.encode("utf-8")) for text in before.values()) > 2_000_000:
                raise ValueError("node_scope_too_large")
            return target, before, {**base_map, **fixed_map}
        except ValueError as error:
            failures.append(str(error))
    raise ValueError(failures[0])
