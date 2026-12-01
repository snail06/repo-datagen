"""Source and test classification for Git history tasks."""
from pathlib import PurePosixPath
import re


EXTENSIONS = {
    "Python": ".py .pyi .pyw",
    "JavaScript": ".js .jsx .mjs .cjs",
    "TypeScript": ".ts .tsx .mts .cts",
    "Go": ".go",
    "Rust": ".rs",
    "Java": ".java",
    "Kotlin": ".kt .kts",
    "C": ".c .h",
    "C++": ".cc .cpp .cxx .hh .hpp .hxx .ipp .ixx",
    "C#": ".cs",
    "F#": ".fs .fsi .fsx",
    "Visual Basic": ".vb",
    "Swift": ".swift",
    "Objective-C": ".m .mm",
    "Dart": ".dart",
    "Ruby": ".rb .rake .gemspec",
    "PHP": ".php .phtml",
    "Shell": ".sh .bash .zsh .fish .ksh",
    "PowerShell": ".ps1 .psm1 .psd1",
    "Batch": ".bat .cmd",
    "Perl": ".pl .pm",
    "Lua": ".lua",
    "Scala": ".scala .sc",
    "Groovy": ".groovy .gradle",
    "Elixir": ".ex .exs",
    "Erlang": ".erl .hrl",
    "Haskell": ".hs .lhs",
    "OCaml": ".ml .mli",
    "Clojure": ".clj .cljs .cljc",
    "Lisp": ".lisp .el .scm .rkt",
    "R": ".r",
    "Julia": ".jl",
    "Zig": ".zig",
    "Nim": ".nim",
    "Fortran": ".f .f90 .f95 .for",
    "Solidity": ".sol",
    "Verilog": ".v .sv .svh",
    "VHDL": ".vhd .vhdl",
    "Assembly": ".s .asm",
    "SQL": ".sql",
    "Web": ".html .htm .css .scss .less .vue .svelte .astro",
    "Protocol Buffers": ".proto",
    "GraphQL": ".graphql .gql",
    "Infrastructure": ".tf .bzl .cmake .nix",
}
BY_SUFFIX = {suffix: language for language, suffixes in EXTENSIONS.items() for suffix in suffixes.split()}
SOURCE_NAMES = {"dockerfile": "Dockerfile", "containerfile": "Dockerfile", "makefile": "Make",
                "cmakelists.txt": "CMake", "rakefile": "Ruby", "jenkinsfile": "Groovy",
                "build": "Bazel", "build.bazel": "Bazel", "workspace.bazel": "Bazel"}
SUPPORT_NAMES = {
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock",
    "go.mod", "go.sum", "cargo.toml", "cargo.lock", "pyproject.toml", "poetry.lock", "uv.lock",
    "requirements.txt", "gemfile", "gemfile.lock", "pom.xml", "gradle.properties",
    "composer.json", "composer.lock", "pubspec.yaml", "pubspec.lock", "mix.lock",
}
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "e2e", "integration-tests"}
TEST_NAME = re.compile(r"(^test_|(?:[._-](?:test|spec|e2e))$|(?:Test|Tests|Spec)$)")
TEST_SYMBOL = re.compile(
    r"""\b(?:it|test|describe)\s*\(\s*['"]([^'"\r\n]{1,120})|"""
    r"\b(?:func\s+)?((?:Test|test_)\w+)\s*\(|#\[test\]\s*fn\s+(\w+)"
)


def source_language(path, extra_extensions=()):
    name = PurePosixPath(path)
    suffix = name.suffix.lower()
    return (SOURCE_NAMES.get(name.name.lower()) or BY_SUFFIX.get(suffix)
            or ("Custom" if suffix in extra_extensions else None))


def support_file(path):
    name = PurePosixPath(path).name.lower()
    return name in SUPPORT_NAMES or bool(re.fullmatch(r"tsconfig(?:\.[\w-]+)?\.json", name))


def test_path(path):
    name = PurePosixPath(path)
    return (any(part.lower() in TEST_DIRS for part in name.parts[:-1])
            or bool(TEST_NAME.search(name.stem)) or name.stem.lower() in ("test", "conftest", "tests"))


def test_symbols(text):
    return {next(group for group in match.groups() if group) for match in TEST_SYMBOL.finditer(text)}
