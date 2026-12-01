"""Conservative Node Harbor snapshots for self-contained behavioral tests."""
import os
import posixpath
import re
from pathlib import PurePosixPath

from datagen.processors.basic import SECRET_PATTERNS

NODE_EXTENSIONS = {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"}
# Full bookworm image ships git + python3, so task builds do not need apt-get.
NODE_IMAGE = os.environ.get("DATAGEN_NODE_IMAGE", "node:24-bookworm")
NODE_DEPS = os.environ.get("DATAGEN_NODE_DEPS", "/data1/train/datasets/work/deps/node_modules")
BUILTINS = {"assert", "assert/strict", "buffer", "child_process", "cluster", "crypto", "dgram",
            "dns", "dns/promises", "events", "fs", "fs/promises", "http", "https", "module", "net",
            "os", "path", "path/posix", "path/win32", "perf_hooks", "process", "querystring",
            "readline", "stream", "stream/promises", "string_decoder", "test", "tls", "timers",
            "timers/promises", "tty", "url", "util", "v8", "vm", "worker_threads", "zlib"}
IMPORTS = re.compile(
    r"""\b(?:from\s*|import\s*(?:\(\s*)?|require\s*\(\s*)['"]([^'"\r\n]+)['"]"""
)
TYPE_ONLY = re.compile(
    r"""^[ \t]*(?:import|export)[ \t]+type[ \t]+(?:\{[^{}]*\}|[\w$]+)[ \t\r\n]+from[ \t]*['"][^'"\r\n]+['"]""",
    re.MULTILINE,
)
UNSUPPORTED = re.compile(r"""\b(?:require|import)\s*\(\s*(?!\s*['"])|\b(?:readFile(?:Sync)?|readdir(?:Sync)?|execSync|spawnSync|fetch)\s*\(""")
UI_DEPENDENCY = re.compile(r"\b(?:jsdom|@testing-library|playwright|puppeteer|chromium|react-dom/test-utils)\b", re.I)


def node_test_targets(tests):
    return sorted(path for path, text in tests.items() if PurePosixPath(path).suffix in NODE_EXTENSIONS
                  and "node:test" in text and not UNSUPPORTED.search(text)
                  and not UI_DEPENDENCY.search(text))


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
        if revision not in tracked:
            tracked[revision] = tracked_paths(revision)

        def candidates(path):
            suffix = PurePosixPath(path).suffix
            if suffix in NODE_EXTENSIONS:
                out = [path]
                if suffix in (".js", ".mjs", ".cjs"):
                    stem = path[: -len(suffix)]
                    out.extend(f"{stem}{item}" for item in (".ts", ".tsx", ".mts", ".cts"))
                return out
            return [f"{path}{item}" for item in NODE_EXTENSIONS] + \
                [f"{path}/index{item}" for item in NODE_EXTENSIONS]

        def resolve(path):
            for candidate in candidates(path):
                if candidate in tracked[revision]:
                    return candidate
            return None

        def alias_paths(importer, name):
            rest = name[2:]
            bases = ["server", "src"] if importer.startswith("server/") else \
                (["src", "server"] if importer.startswith("src/") else ["server", "src"])
            found = []
            for base in bases:
                resolved = resolve(posixpath.normpath(posixpath.join(base, rest)))
                if resolved and resolved not in found:
                    found.append(resolved)
            return found

        def external_package(name):
            if name.startswith("node:"):
                return True
            parts = name.split("/")
            package = "/".join(parts[:2]) if name.startswith("@") else parts[0]
            return bool(NODE_DEPS) and os.path.isdir(os.path.join(NODE_DEPS, *package.split("/")))

        while pending:
            file = pending.pop()
            if file in visited:
                continue
            visited.add(file)
            if len(visited) > 250:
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
                if name.startswith("@/"):
                    matches = alias_paths(file, name)
                    if not matches:
                        raise ValueError("node_unsupported_import")
                    path = matches[0]
                elif name.startswith(("./", "../")):
                    path = posixpath.normpath(posixpath.join(posixpath.dirname(file), name))
                    if path.startswith("../") or "\\" in path or ":" in path:
                        raise ValueError("unsafe_snapshot_path")
                    resolved = resolve(path)
                    if not resolved:
                        raise ValueError("node_unsupported_import")
                    if PurePosixPath(path).suffix not in NODE_EXTENSIONS:
                        resolutions[f"{file}::{name}"] = resolved
                    path = resolved
                elif external_package(name):
                    # Supplied by /opt/deps/node_modules in the task image.
                    continue
                else:
                    raise ValueError("node_external_dependency")
                pending.append(path)
        return blobs, resolutions

    failures = []
    for target in targets:
        try:
            before, base_map = tree(parent, target)
            after, fixed_map = tree(commit, target)
            if any(path != fixed_map[key] for key, path in base_map.items() if key in fixed_map):
                raise ValueError("node_unsupported_import")
            if not {path for path in sources if path in before.keys() | after.keys()}:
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
