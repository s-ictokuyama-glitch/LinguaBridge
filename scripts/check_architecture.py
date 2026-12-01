"""server の明示的な実行時 import を検査する。--dot で同じ依存を出力する。"""
from __future__ import annotations

import argparse
import ast
import sys
from collections.abc import Iterator
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTTP_ADAPTERS = {"server.main", "server.serving", "server.source_access"}
WEB_PACKAGES = {"fastapi", "starlette", "uvicorn"}
DEV_PACKAGES = {"scripts", "tests", "qa_checks"}


def runtime_imports(node: ast.AST, package: str, modules: set[str]) -> Iterator[str]:
    if isinstance(node, ast.If) and ast.unparse(node.test) in {
        "TYPE_CHECKING", "typing.TYPE_CHECKING",
    }:
        for child in node.orelse:
            yield from runtime_imports(child, package, modules)
    elif isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name
    elif isinstance(node, ast.ImportFrom):
        base = resolve_name("." * node.level + (node.module or ""), package)
        for alias in node.names:
            child_name = f"{base}.{alias.name}"
            yield child_name if child_name in modules else base
    else:
        for child in ast.iter_child_nodes(node):
            yield from runtime_imports(child, package, modules)


def import_graph(server: Path) -> dict[str, set[str]]:
    paths = {}
    for path in sorted(server.rglob("*.py")):
        parts = path.relative_to(server.parent).with_suffix("").parts
        module = ".".join(parts[:-1] if path.stem == "__init__" else parts)
        paths[module] = path

    modules = set(paths)
    graph = {}
    for name, path in paths.items():
        package = name if path.stem == "__init__" else name.rpartition(".")[0]
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        graph[name] = set(runtime_imports(tree, package, modules))
    return graph


def violations(graph: dict[str, set[str]]) -> list[str]:
    problems = []
    for name, imports in graph.items():
        for target in sorted(imports):
            root = target.partition(".")[0]
            if root in DEV_PACKAGES or (
                name not in HTTP_ADAPTERS and (root in WEB_PACKAGES or target in HTTP_ADAPTERS)
            ):
                problems.append(f"{name} -> {target}")

    try:
        internal = {name: deps & graph.keys() for name, deps in graph.items()}
        TopologicalSorter(internal).prepare()
    except CycleError as error:
        problems.append("import cycle: " + " -> ".join(error.args[1]))
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dot", action="store_true", help="server 内の依存を Graphviz DOT で出力")
    args = parser.parse_args()
    graph = import_graph(ROOT / "server")
    if args.dot:
        print("digraph server {")
        for name, deps in graph.items():
            print(f'  "{name}";')
            for dep in sorted(deps & graph.keys()):
                print(f'  "{name}" -> "{dep}";')
        print("}")
    problems = violations(graph)
    for problem in problems:
        print(problem, file=sys.stderr)
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
