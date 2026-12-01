"""Bounded repository task generation for the local workbench."""
from __future__ import annotations

import ast
import copy
import difflib
import hashlib
import json
import os
import re
import subprocess
from collections import Counter
from pathlib import PurePosixPath

from datagen.core.base import Generator
from datagen.core.registry import register
from datagen.core.schema import Sample
from datagen.evidence.classify import blocking_flags, classify_test_environment
from datagen.exporters.node_runtime import node_test_targets
from datagen.generation.commit_filter import commit_intent, complexity_v2, eligible_commit
from datagen.generators.repository_languages import source_language, support_file, test_path, test_symbols
from datagen.generators.task_model import TaskModel
from datagen.sources.git_repo import is_test_path


def git_output(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True,
        encoding="utf-8", errors="replace", timeout=90,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
    ).stdout


def files(path, *args):
    paths = git_output(path, *args).split("\0")
    return [p for p in paths if p and all(
        part not in {"", ".", "..", ".git"} for part in p.split("/")
    ) and not any(c in p for c in "\\:\r\n\t")]


def read_blob(path, revision, name, max_bytes=32_000):
    spec = f"{revision}:{name}"
    try:
        if int(git_output(path, "cat-file", "-s", spec)) > max_bytes:
            return None
        data = git_output(path, "show", spec)
    except subprocess.CalledProcessError:
        return None
    return data if "\0" not in data and "\ufffd" not in data else None


def source(snapshot, commit, generator, parent=None):
    return dict(repo=snapshot.repo_id, repo_path=snapshot.path, repo_url=snapshot.url, commit=commit,
                generator=generator, parent=parent)


def candidate(**fields):
    """Keep IDs stable across runs of the same strategy on the same snapshot."""
    origin = fields["source"]
    identity = [origin.get("repo_url") or origin["repo"], origin["commit"], origin["generator"],
                fields["kind"], fields["problem"], fields["reference"]]
    key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:24]
    return Sample(id=key, **fields)


def complexity(patch, paths, tests):
    files = len(paths)
    hunks = sum(line.startswith("@@ ") for line in patch.splitlines())
    lines = sum(line[:1] in {"+", "-"} and not line.startswith(("+++", "---"))
                for line in patch.splitlines())
    level = ("hard" if files >= 2 and hunks >= 3 and lines >= 25 else
             "medium" if files >= 2 or hunks >= 2 or lines >= 12 else "easy")
    return {"level": level, "files": files, "hunks": hunks, "changed_lines": lines,
            "test_files": len(tests), "method": "patch_complexity_v1"}


FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
SECURITY_FIX = re.compile(
    r"\b(?:CVE-\d{4}-\d+|GHSA-[\w-]+|vulnerabilit\w*|security fix|security patch|injection attack|auth bypass)\b"
    r"|安全漏洞|权限绕过|安全补丁",
    re.I,
)


def symbols(tree, prefix=""):
    for node in tree.body:
        if isinstance(node, FUNCTIONS):
            yield prefix + node.name, node
        elif isinstance(node, ast.ClassDef):
            yield from symbols(node, prefix + node.name + ".")


def semantic_delta(before, after, include_removed=True):
    """Ignore formatting, comments and docstring-only changes."""
    def signature(node):
        node = copy.deepcopy(node)
        for part in ast.walk(node):
            if isinstance(part, (ast.Module, ast.ClassDef, *FUNCTIONS)) and ast.get_docstring(part) is not None:
                part.body.pop(0)
        return ast.dump(node, include_attributes=False)

    old, new = ast.parse(before), ast.parse(after)
    if signature(old) == signature(new):
        return False, []
    old_symbols = {name: signature(node) for name, node in symbols(old)}
    new_symbols = {name: signature(node) for name, node in symbols(new)}
    considered = old_symbols.keys() | new_symbols.keys() if include_removed else new_symbols.keys()
    changed = sorted(name for name in considered
                     if old_symbols.get(name) != new_symbols.get(name))
    return True, changed[:20]


def commit_description(message):
    """Keep the original intent and omit Git trailers from the learner's prompt."""
    lines = message.splitlines()
    while lines and re.match(r"^(?:[A-Za-z][\w-]*-by|Change-Id|Reviewed-on):", lines[-1].strip(), re.I):
        lines.pop()
        while lines and not lines[-1].strip():
            lines.pop()
    return "\n".join(lines).strip()


def file_delta(path, before, after, test=False):
    if path.endswith(".py"):
        return semantic_delta(before, after, include_removed=not test)
    changed = before != after
    if not test or not changed:
        return changed, []
    names = set()
    for line in difflib.unified_diff(before.splitlines(), after.splitlines(), n=0):
        if line.startswith("+") and not line.startswith("+++"):
            names.update(test_symbols(line[1:]))
    return changed, sorted(names)[:20]


@register("generator", "workbench_commits")
class WorkbenchCommits(Generator):
    def __init__(self, ctx, limit, test_cmd=None, difficulty="any", include_reversions=False,
                 include_commits=True, model_budget=20, extra_extensions=(), harbor_only=False, defer_model=False,
                 require_fix=False, min_changed_lines=3, require_new_test=False, max_per_module=3,
                 commit_offset=0):
        super().__init__(ctx)
        self.limit, self.test_cmd = limit, test_cmd
        self.difficulty, self.include_reversions, self.include_commits = difficulty, include_reversions, include_commits
        self.model = TaskModel(ctx, model_budget)
        self.extra_extensions = set(extra_extensions)
        self.harbor_only = harbor_only
        self.defer_model = defer_model
        self.require_fix = require_fix
        self.min_changed_lines = min_changed_lines
        self.require_new_test = require_new_test
        self.max_per_module = max_per_module
        self.commit_offset = max(0, int(commit_offset))
        self.skipped_commits = Counter()

    def generate(self, snap):
        produced = 0
        # Leave room in the workbench's 64 MiB input limit for synthetic samples.
        remaining_bytes = 44 * 1024 * 1024
        module_counts = Counter()
        # Scan more history than the requested output cap when difficulty filters are active.
        for entry in git_output(snap.path, "rev-list", "--parents", "--no-merges",
                                f"--skip={self.commit_offset}",
                                f"--max-count={min(1000, max(30, self.limit * 8))}", snap.commit).splitlines():
            parts = entry.split()
            if len(parts) != 2:
                continue
            commit, parent = parts
            message = git_output(snap.path, "show", "-s", "--format=%B", commit).strip()
            if not 10 <= len(message) <= 4000 or SECURITY_FIX.search(message):
                self.skipped_commits["commit_message"] += 1
                continue
            if commit_intent(message) == "chore":
                self.skipped_commits["intent:chore"] += 1
                continue
            change_list = git_output(snap.path, "diff", "--name-status", "-z", "--no-renames",
                                     parent, commit, "--").rstrip("\0").split("\0")
            changes = list(zip(change_list[::2], change_list[1::2]))
            statuses = {path: status for status, path in changes}
            if len(changes) > 12:
                self.skipped_commits["too_many_files"] += 1
                continue
            # A partial fix can apply cleanly while silently omitting an added module,
            # dependency or fixture. Accept only changes we can faithfully replay.
            relevant = [(status, p) for status, p in changes if not p.lower().endswith((".md", ".rst"))]
            languages = {p: source_language(p, self.extra_extensions) for _, p in relevant}
            test_paths = [p for status, p in relevant if languages[p] and test_path(p)]
            if any((not languages[p] and not support_file(p)) or
                   status not in (("A", "M") if p in test_paths else ("A", "M", "D"))
                   or any(c in p for c in "\\:\r\n\t") for status, p in relevant):
                self.skipped_commits["unsupported_changes"] += 1
                continue
            code = [p for _, p in relevant if p not in test_paths]
            sources = [p for p in code if languages[p]]
            if not sources or len(code) > 7 or not any(statuses[p] != "A" for p in sources):
                self.skipped_commits["source_scope"] += 1
                continue
            if self.require_new_test and not test_paths:
                self.skipped_commits["no_test_change"] += 1
                continue
            try:
                patch = git_output(snap.path, "diff", "--no-ext-diff", "--no-textconv",
                                   "--no-color", "--no-renames", "--src-prefix=a/", "--dst-prefix=b/",
                                   parent, commit, "--", *code)
            except subprocess.CalledProcessError:
                self.skipped_commits["git_object_unavailable"] += 1
                continue
            if (not patch or len(patch) > 24_000 or "Binary files " in patch
                or re.search(r"^(?:new file mode|deleted file mode|old mode|new mode|index .*?) (?:120000|160000)$",
                             patch, re.MULTILINE)):
                self.skipped_commits["unsupported_patch"] += 1
                continue
            before = {p: read_blob(snap.path, parent, p, 100_000) for p in code if statuses[p] != "A"}
            after = {p: read_blob(snap.path, commit, p, 100_000) for p in code if statuses[p] != "D"}
            tests = {p: read_blob(snap.path, commit, p, 100_000) for p in test_paths}
            old_tests = {p: "" if statuses[p] == "A" else read_blob(snap.path, parent, p, 100_000)
                         for p in tests}
            if (any(v is None for v in (*before.values(), *after.values(), *tests.values(), *old_tests.values()))
                or sum(len(v) for v in (*before.values(), *tests.values())) > 220_000):
                self.skipped_commits["blob_budget"] += 1
                continue
            try:
                deltas = {p: file_delta(p, before.get(p, ""), after.get(p, "")) for p in sources}
                test_deltas = {p: file_delta(p, old_tests[p], tests[p], test=True) for p in tests}
            except (SyntaxError, ValueError):
                self.skipped_commits["invalid_source"] += 1
                continue
            if not any(changed for changed, _ in deltas.values()):
                self.skipped_commits["no_source_delta"] += 1
                continue
            changed_tests = {p: names for p, (changed, names) in test_deltas.items() if changed and
                             (not p.endswith(".py") or any(name.rsplit(".", 1)[-1].startswith("test")
                                                           for name in names))}
            changed_lines = sum(line[:1] in {"+", "-"} and not line.startswith(("+++", "---"))
                                for line in patch.splitlines())
            hunks = sum(line.startswith("@@ ") for line in patch.splitlines())
            ok, reason = eligible_commit(
                message, changed_lines=changed_lines, files=len(sources), hunks=hunks,
                has_tests=bool(test_paths), require_fix=self.require_fix,
                min_changed_lines=self.min_changed_lines, require_new_test=self.require_new_test)
            if not ok:
                self.skipped_commits[reason] += 1
                continue
            estimate = complexity_v2(
                patch, code, tests, message=message,
                changed_symbols=sum(len(names) for _, names in deltas.values()))
            if self.difficulty not in ("any", estimate["level"]):
                self.skipped_commits["difficulty"] += 1
                continue
            python_verifier = changed_tests and all(p.endswith(".py") for p in (*code, *tests))
            verifier = {"type": "tests", "test_cmd": self.test_cmd} if python_verifier and self.test_cmd else None
            runtime_languages = {languages[p] for p in sources}
            if (not verifier and changed_tests and runtime_languages <= {"JavaScript", "TypeScript"}
                and node_test_targets({p: tests[p] for p in changed_tests})):
                verifier = {"type": "tests", "runtime": "node-native"}
            if self.harbor_only and not verifier:
                self.skipped_commits["harbor_no_supported_tests"] += 1
                continue
            module = sources[0].split("/", 1)[0]
            if module_counts[module] >= self.max_per_module:
                self.skipped_commits["module_quota"] += 1
                continue
            commit_date = git_output(snap.path, "show", "-s", "--format=%cI", commit).strip()
            provenance = source(snap, commit, self.plugin_name, parent)
            provenance["date"] = commit_date
            is_regression = self.include_reversions and changed_tests and re.search(
                r"\b(fix(?:es|ed)?|correct(?:s|ed)?|regression|repair(?:s|ed)?)\b|修复|纠正",
                message, re.IGNORECASE)
            if not self.include_commits and not is_regression:
                self.skipped_commits["no_regression_evidence"] += 1
                continue
            problem = commit_description(message) or message
            issue_refs = sorted(set(re.findall(r"(?<![\w#])#\d+|https://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/\d+", message)))[:12]
            added_lines = [line[1:] for line in patch.splitlines() if line.startswith("+")
                           and not line.startswith("+++")]
            evidence = {"description": problem, "test_changes": changed_tests,
                        "patch": patch}
            proposal, model_status = (None, {"status": "deferred"}) if self.defer_model else self.model.propose(
                evidence, {0}, added_lines
            )
            if proposal:
                _, problem = proposal
            labels = {"estimated_difficulty": estimate, "complexity_v2": estimate,
                      "generation_model": model_status,
                      "languages": sorted({languages[p] for p in sources}),
                      "commit_evidence": {"changed_symbols": {p: names for p, (_, names) in deltas.items()},
                                          "changed_test_symbols": changed_tests, "issue_refs": issue_refs}}
            batch = []
            if self.include_commits:
                batch.append(candidate(kind="code_edit", problem=problem, reference=patch,
                                       context={"files": before, "test_files_after": tests}, verifier=verifier,
                                       labels=labels, source=provenance))
            if is_regression:
                batch.append(candidate(kind="bug_fix", problem=problem, reference=patch,
                                       context={"buggy_files": before, "test_files_after": tests},
                                       labels={**labels, "injection": "historical_regression"},
                                       verifier=verifier, source={**provenance, "historical_parent": parent,
                                                                  "generator": "historical_regression"}))
            remaining_bytes -= sum(len(json.dumps(sample.to_dict(), ensure_ascii=False).encode("utf-8")) + 1
                                   for sample in batch)
            if remaining_bytes < 0:
                self.skipped_commits["dataset_budget"] += 1
                return
            yield from batch
            module_counts[module] += 1
            produced += 1
            if produced >= self.limit:
                return


BOUNDARY = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt}
ARITHMETIC = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Add}
SENSITIVE = re.compile(
    r"auth|credential|password|token|permission|privileg|crypto|security|sanitiz|validat|signature|csrf|session",
    re.I,
)


def mutation_options(function):
    """Only offer local numeric changes with preserved Python syntax."""
    if isinstance(function, (*FUNCTIONS, ast.ClassDef, ast.Lambda)):
        return
    if isinstance(function, ast.Compare) and len(function.ops) == 1 and type(function.ops[0]) in BOUNDARY:
        right = function.comparators[0]
        if isinstance(function.left, ast.Name) and isinstance(right, ast.Constant) and type(right.value) is int:
            changed = ast.Compare(left=function.left, ops=[BOUNDARY[type(function.ops[0])]()], comparators=[right])
            yield "comparison_boundary", function, f"({ast.unparse(changed)})"
    if isinstance(function, ast.BinOp) and type(function.op) in ARITHMETIC:
        left, right = function.left, function.right
        if isinstance(left, ast.Name) and isinstance(right, ast.Constant) and type(right.value) is int:
            if 1 <= right.value <= 100:
                changed = ast.BinOp(left=left, op=ARITHMETIC[type(function.op)](), right=right)
                yield "arithmetic_operator", function, f"({ast.unparse(changed)})"
                yield "integer_offset", right, str(right.value + 1)
    for child in ast.iter_child_nodes(function):
        yield from mutation_options(child)


def test_symbol_index(snap, paths):
    index = {}
    texts = {}
    for path in paths:
        code = read_blob(snap.path, snap.commit, path) or ""
        texts[path] = code
        try:
            tree = ast.parse(code)
        except (SyntaxError, ValueError):
            continue
        for name, node in symbols(tree):
            if not name.rsplit(".", 1)[-1].startswith("test"):
                continue
            for call in (part.func for part in ast.walk(node) if isinstance(part, ast.Call)):
                target = call.id if isinstance(call, ast.Name) else call.attr if isinstance(call, ast.Attribute) else None
                if target:
                    index.setdefault(target, set()).add(f"{path}::{name}")
    return index, texts


def render_mutation(code, path, node, replacement):
    if node.lineno != node.end_lineno:
        return None
    if not code.endswith("\n"):
        return None
    lines = [line + "\n" for line in code[:-1].split("\n")]
    index = node.lineno - 1
    line = lines[index].encode("utf-8")
    revised = line[:node.col_offset] + replacement.encode() + line[node.end_col_offset:]
    buggy_lines = lines.copy()
    buggy_lines[index] = revised.decode("utf-8")
    buggy = "".join(buggy_lines)
    if buggy == code:
        return None
    try:
        if ast.dump(ast.parse(code)) == ast.dump(ast.parse(buggy)):
            return None
    except (SyntaxError, ValueError):
        return None
    patch = "".join(difflib.unified_diff(buggy_lines, lines, f"a/{path}\t", f"b/{path}\t"))
    return buggy, patch


@register("generator", "workbench_mutations")
class WorkbenchMutations(Generator):
    """Generate one local functional mutation per eligible function."""

    def __init__(self, ctx, limit, difficulty="any", model_budget=20, defer_model=False,
                 test_cmd=None, max_per_file=1, exclude_external=True, min_related_tests=1,
                 candidate_offset=0):
        super().__init__(ctx)
        self.limit, self.difficulty = limit, difficulty
        self.model = TaskModel(ctx, model_budget)
        self.defer_model = defer_model
        self.test_cmd = test_cmd
        self.max_per_file = max(1, int(max_per_file))
        self.exclude_external = exclude_external
        self.min_related_tests = max(0, int(min_related_tests))
        self.candidate_offset = max(0, int(candidate_offset))

    def generate(self, snap):
        paths = [p for p in files(snap.path, "ls-tree", "-r", "--name-only", "-z", snap.commit)
                 if p.endswith(".py")]
        index, test_texts = test_symbol_index(snap, [p for p in paths if is_test_path(p)][:400])
        allowed_tests = set(test_texts)
        if self.exclude_external:
            for path in list(allowed_tests):
                flags = blocking_flags(classify_test_environment({path: test_texts[path]}), False)
                if flags:
                    allowed_tests.discard(path)
        targets = []
        for path in [p for p in paths if not is_test_path(p) and not SENSITIVE.search(p)][:200]:
            code = read_blob(snap.path, snap.commit, path)
            if not code:
                continue
            try:
                tree = ast.parse(code)
            except (SyntaxError, ValueError):
                continue
            for name, node in symbols(tree):
                snippet = ast.get_source_segment(code, node)
                if node.decorator_list or not snippet or SENSITIVE.search(snippet):
                    continue
                related = [test_id for test_id in sorted(index.get(node.name, ()))
                           if test_id.split("::", 1)[0] in allowed_tests][:5]
                doc = (ast.get_docstring(node) or "").splitlines()
                contract = doc[0].strip()[:300] if doc else ""
                if not related and not contract:
                    continue
                if self.test_cmd and len(related) < self.min_related_tests:
                    continue
                branches = sum(isinstance(part, (ast.If, ast.IfExp, ast.For, ast.While, ast.Match, ast.Try))
                               for part in ast.walk(node))
                lines = node.end_lineno - node.lineno + 1
                level = ("hard" if branches >= 3 or (branches >= 2 and len(related) >= 2 and lines >= 18)
                         else "medium" if branches >= 2 or (branches and lines >= 10) else "easy")
                if self.difficulty not in ("any", level):
                    continue
                options = []
                operators = set()
                for op, target, replacement in (item for statement in node.body for item in mutation_options(statement)):
                    if op in operators:
                        continue
                    rendered = render_mutation(code, path, target, replacement)
                    if rendered:
                        options.append((op, target, replacement))
                        operators.add(op)
                if options:
                    targets.append((path, name, contract, related, branches, level, code, options))
        targets.sort(key=lambda item: (-len(item[3]), -item[4], item[0], item[1]))
        counts = {operator: 0 for operator in ("comparison_boundary", "arithmetic_operator", "integer_offset")}
        per_file = Counter()
        commit_date = git_output(snap.path, "show", "-s", "--format=%cI", snap.commit).strip()
        for path, name, contract, related, branches, level, code, options in \
                targets[self.candidate_offset:self.candidate_offset + self.limit]:
            if per_file[path] >= self.max_per_file:
                continue
            choice = min(range(len(options)), key=lambda i: (counts[options[i][0]], i))
            evidence = {"function": name, "contract": contract, "related_tests": related,
                        "choices": [{"choice": i, "operator": op,
                                     "original_expression": ast.get_source_segment(code, target),
                                     "mutated_expression": replacement}
                                    for i, (op, target, replacement) in enumerate(options)]}
            proposal, model_status = (None, {"status": "deferred"}) if self.defer_model else self.model.propose(
                evidence, set(range(len(options))),
                [item["original_expression"] or "" for item in evidence["choices"]],
            )
            problem = "仓库中有一处计算结果与预期不符，请定位并修复，使相关测试恢复通过，同时保持其他行为一致。"
            if contract:
                problem += f" 函数约定：{contract}"
            if proposal:
                choice, problem = proposal
            op, target, replacement = options[choice]
            buggy, patch = render_mutation(code, path, target, replacement)
            counts[op] += 1
            per_file[path] += 1
            related_files = sorted({test_id.split("::", 1)[0] for test_id in related})
            test_files = {test_path: test_texts[test_path] for test_path in related_files}
            context = {"buggy_files": {path: buggy}, "function": name}
            if test_files:
                context["test_files_after"] = test_files
            verifier = {"type": "tests", "test_cmd": self.test_cmd} if self.test_cmd and test_files else None
            estimate = {**complexity_v2(patch, [path], test_files), "level": level,
                        "branches": branches, "method": "mutation_context_v1"}
            provenance = source(snap, snap.commit, self.plugin_name)
            provenance["date"] = commit_date
            yield candidate(
                kind="bug_fix", problem=problem, reference=patch,
                context=context,
                source=provenance,
                labels={"verification": "synthetic_unverified", "estimated_difficulty": estimate,
                        "complexity_v2": estimate, "mutation_operator": op,
                        "related_test_symbols": related, "languages": ["Python"],
                        "generation_model": model_status},
                verifier=verifier,
            )
