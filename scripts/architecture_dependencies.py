"""Check the full AST graph. Print both graphs as JSON unless --check is used."""

import argparse
import ast
import json
import sys
from collections import deque
from itertools import pairwise
from pathlib import Path

type Edge = tuple[str, str]
type Site = tuple[str, int, str]  # repository-relative file, line, resolved import
type Edges = dict[Edge, list[Site]]

# A minimum inventory, never a filter on discovery or reachability.
REQUIRED_PACKAGES = frozenset(
    {
        "agent_runtime",
        "agent_templates",
        "approvals",
        "artifacts",
        "control_plane",
        "core",
        "evaluation",
        "feedback",
        "handoffs",
        "knowledge",
        "mcp",
        "memory",
        "model_gateway",
        "observability",
        "support",
        "threads",
        "tools",
        "wiki",
    }
)
_NO_EVALUATION = {"agent_runtime", "tools", "approvals", "threads"}
_APPS = "apps/"  # distinct from a possible packages.apps business package


def _source(file: Path) -> str:
    return file.stem if len(file.parts) == 2 else file.parts[1]


class _Imports(ast.NodeVisitor):
    def __init__(self, file: Path, edges: Edges, *, eager: bool):
        self.file = file
        self.edges = edges
        self.eager = eager

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if not self.eager:
            self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_If(self, node: ast.If) -> None:
        if ast.unparse(node.test) in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
            for statement in node.orelse:
                self.visit(statement)
        else:
            self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.record(node.lineno, alias.name)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        path = node.module or ""
        if node.level:
            base = self.file.parts[: -node.level]
            path = ".".join((*base, path) if path else base)
        if path in ("packages", "apps"):
            for alias in node.names:
                self.record(node.lineno, f"{path}.{alias.name}")
        else:
            self.record(node.lineno, path)

    def record(self, line: int, path: str) -> None:
        if path == "apps" or path.startswith("apps."):
            target = _APPS
        elif path.startswith("packages."):
            target = path.split(".")[1]
        else:
            return
        source = _source(self.file)
        if source != target:
            self.edges.setdefault((source, target), []).append((self.file.as_posix(), line, path))


def _paths(start: str, graph: dict[str, list[str]]) -> dict[str, list[str]]:
    """BFS with a nonempty return path to start when it belongs to a cycle."""
    paths = {}
    queue = deque([[start]])
    while queue:
        path = queue.popleft()
        for target in graph[path[-1]]:
            if target not in paths:
                paths[target] = [*path, target]
                if target != start:
                    queue.append(paths[target])
    return paths


def _report(packages: list[str], imports: Edges) -> dict:
    graph = {name: [] for name in packages}
    edges = {}
    apps = {}
    for (source, target), sites in sorted(imports.items()):
        if target == _APPS:
            apps[source] = sites
        else:
            edges[f"{source} > {target}"] = sites
            graph[source].append(target)
            graph.setdefault(target, [])

    paths = {name: _paths(name, graph) for name in graph}
    components = {
        tuple(sorted({name} | {other for other in reachable if name in paths[other]}))
        for name, reachable in paths.items()
    }
    mutual = [(a, b) for a in packages for b in graph[a] if a < b and a in graph[b]]
    return {
        "edge_count": len(edges),
        "import_count": sum(map(len, edges.values())),
        "mutual_count": len(mutual),
        "mutual": mutual,
        "components": sorted(components, key=lambda group: (-len(group), group)),
        "shortest_cycles": {name: p[name] for name, p in paths.items() if name in p},
        "apps": apps,
        "edges": edges,
    }


def scan(root: Path) -> dict:
    """Scan packages below a repository root. Each edge retains all import sites."""
    directory = root / "packages"
    if not directory.is_dir():
        raise FileNotFoundError(directory)
    files = sorted(
        p.relative_to(root) for p in directory.rglob("*.py") if p != directory / "__init__.py"
    )
    full: Edges = {}
    eager: Edges = {}
    for file in files:
        tree = ast.parse((root / file).read_text("utf-8-sig"), filename=file.as_posix())
        _Imports(file, full, eager=False).visit(tree)
        _Imports(file, eager, eager=True).visit(tree)
    packages = sorted({_source(file) for file in files})
    return {
        "file_count": len(files),
        "packages": packages,
        "full": _report(packages, full),
        "eager": _report(packages, eager),
    }


def _locations(sites: list[Site]) -> str:
    return ", ".join(f"{file}:{line} ({path})" for file, line, path in sites)


def violations(report: dict) -> list[str]:
    """Evaluate the full graph, including function-local imports and newly discovered nodes."""
    errors = [
        f"missing package: packages/{name}"
        for name in sorted(REQUIRED_PACKAGES.difference(report["packages"]))
    ]
    graph = report["full"]
    for edge, sites in graph["edges"].items():
        source, target = edge.split(" > ")
        if source == "core" or (source in _NO_EVALUATION and target == "evaluation"):
            errors.append(f"forbidden import {edge}: {_locations(sites)}")
    for source in ("knowledge", "core"):
        if sites := graph["apps"].get(source):
            errors.append(f"forbidden import {source} > apps: {_locations(sites)}")
    for name in ("evaluation", "core"):
        if cycle := graph["shortest_cycles"].get(name):
            steps = []
            for source, target in pairwise(cycle):
                edge = f"{source} > {target}"
                steps.append(f"  {edge}: {_locations(graph['edges'][edge][:1])}")
            errors.append(f"shortest cycle: {' > '.join(cycle)}\n" + "\n".join(steps))
    return errors


def main(root: Path, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="only print failures to stderr")
    args = parser.parse_args(argv)
    report = scan(root)
    if not args.check:
        print(json.dumps(report, indent=2))
    errors = violations(report)
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main(Path(__file__).resolve().parents[1]))
