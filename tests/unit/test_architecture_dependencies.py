import json
from pathlib import Path
from textwrap import dedent

import pytest

from scripts.architecture_dependencies import REQUIRED_PACKAGES, main, scan, violations


def test_repository_full_graph_obeys_boundaries():
    errors = violations(scan(Path(__file__).resolve().parents[2]))
    assert not errors, "\n".join(errors)


def _write(root: Path, name: str, code: str = "") -> None:
    file = root / "packages" / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(dedent(code).lstrip(), encoding="utf-8-sig")


def test_import_sites_and_package_reexports(tmp_path: Path) -> None:
    _write(tmp_path, "__init__.py", "raise AssertionError")
    _write(tmp_path, "a/__init__.py", "from .. import b as public, c")
    _write(tmp_path, "b/__init__.py")
    _write(tmp_path, "c/__init__.py")
    _write(
        tmp_path,
        "a/sub/service.py",
        """
        import packages.b.api as api, packages.c
        from ...b.models import X, Y
        from packages import c as other
        from . import local
        import packages.a, os
        from apps import worker
        import apps.api.routes
        raise AssertionError("must never execute")
        """,
    )
    result = scan(tmp_path)
    assert result["file_count"] == 4
    assert result["packages"] == ["a", "b", "c"]
    graph = result["full"]
    assert graph == result["eager"]
    file = "packages/a/sub/service.py"
    assert graph["edges"] == {
        "a > b": [
            ("packages/a/__init__.py", 1, "packages.b"),
            (file, 1, "packages.b.api"),
            (file, 2, "packages.b.models"),
        ],
        "a > c": [
            ("packages/a/__init__.py", 1, "packages.c"),
            (file, 1, "packages.c"),
            (file, 3, "packages.c"),
        ],
    }
    assert graph["apps"] == {"a": [(file, 6, "apps.worker"), (file, 7, "apps.api.routes")]}
    assert graph["edge_count"] == 2
    assert graph["import_count"] == 6
    assert graph["components"] == [("a",), ("b",), ("c",)]


def test_only_explicit_type_branches_and_function_bodies_are_excluded(tmp_path: Path) -> None:
    _write(tmp_path, "b/__init__.py")
    _write(
        tmp_path,
        "a/types.py",
        """
        if TYPE_CHECKING:
            import packages.b.types
        else:
            from packages.b import X
        if typing.TYPE_CHECKING:
            import packages.b.protocols
        if flag:
            import packages.b.optional
        class Service:
            import packages.b.shared
            def run(self):
                import packages.b.sync
        async def run():
            import packages.b.async_api
        """,
    )
    result = scan(tmp_path)
    eager = result["eager"]["edges"]["a > b"]
    assert [line for _, line, _ in eager] == [4, 8, 10]
    assert [line for _, line, _ in result["full"]["edges"]["a > b"]] == [4, 8, 10, 12, 14]


def test_new_reverse_import_has_location_and_shortens_cycle(tmp_path: Path) -> None:
    _write(tmp_path, "a/__init__.py", "import packages.b")
    _write(tmp_path, "b/__init__.py", "import packages.c")
    _write(tmp_path, "c/__init__.py", "import packages.a")
    _write(tmp_path, "isolated/__init__.py")
    before = scan(tmp_path)["full"]
    assert before["shortest_cycles"]["a"] == ["a", "b", "c", "a"]
    assert before["mutual"] == []

    _write(tmp_path, "b/local.py", "def run():\n    from ..a import service")
    result = scan(tmp_path)
    assert result["eager"] == before
    full = result["full"]
    assert full["edges"].keys() - before["edges"].keys() == {"b > a"}
    assert full["edges"]["b > a"] == [("packages/b/local.py", 2, "packages.a")]
    assert full["mutual"] == [("a", "b")]
    assert full["mutual_count"] == 1
    assert full["components"] == [("a", "b", "c"), ("isolated",)]
    assert full["shortest_cycles"] == {
        "a": ["a", "b", "a"],
        "b": ["b", "a", "b"],
        "c": ["c", "a", "b", "c"],
    }


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    for name in REQUIRED_PACKAGES:
        _write(tmp_path, f"{name}/__init__.py")
    return tmp_path


def test_check_allows_feedback_and_new_packages_and_keeps_json(repo, capsys):
    _write(repo, "feedback/public.py", "from packages.evaluation import api")
    _write(repo, "new_contracts/types.py", "from packages import core")
    _write(repo, "core/hints.py", "if typing.TYPE_CHECKING:\n    import packages.tools")
    assert main(repo, []) == 0
    output = capsys.readouterr()
    assert not output.err
    report = json.loads(output.out)
    assert "feedback > evaluation" in report["full"]["edges"]
    assert "new_contracts > core" in report["eager"]["edges"]
    assert main(repo, ["--check"]) == 0
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("source", ["agent_runtime", "tools", "approvals", "threads"])
def test_local_evaluation_import_fails_with_location(repo, source, capsys):
    _write(repo, f"{source}/nested/new.py", "async def run():\n    from ... import evaluation")
    assert main(repo, ["--check"]) == 1
    output = capsys.readouterr()
    assert not output.out
    assert f"{source} > evaluation" in output.err
    assert f"packages/{source}/nested/new.py:2 (packages.evaluation)" in output.err


@pytest.mark.parametrize("target", ["control_plane", "knowledge", "new_contracts", "apps"])
def test_core_cannot_import_any_business_package(repo, target):
    _write(repo, f"{target}/api.py")
    _write(repo, "core/service.py", f"import packages.{target}.api")
    assert violations(scan(repo)) == [
        f"forbidden import core > {target}: packages/core/service.py:1 (packages.{target}.api)"
    ]


@pytest.mark.parametrize("source", ["knowledge", "core"])
@pytest.mark.parametrize("code", ["import apps", "from apps import api", "import apps.worker"])
def test_forbidden_app_import(repo, source, code):
    _write(repo, f"{source}/bridge.py", code)
    errors = violations(scan(repo))
    assert len(errors) == 1
    assert f"{source} > apps: packages/{source}/bridge.py:1" in errors[0]


@pytest.mark.parametrize("name", ["evaluation", "core"])
def test_any_cycle_fails_even_outside_largest_component(repo, name):
    _write(repo, "a/node.py", "import packages.b")
    _write(repo, "b/node.py", "import packages.c")
    _write(repo, "c/node.py", "import packages.a")
    _write(repo, f"{name}/out.py", "import packages.bridge")
    _write(repo, "bridge.py", f"def back():\n    import packages.{name}")
    report = scan(repo)
    assert name not in report["eager"]["shortest_cycles"]
    errors = violations(report)
    cycle = next(error for error in errors if error.startswith("shortest cycle"))
    assert f"{name} > bridge > {name}" in cycle
    assert f"packages/{name}/out.py:1" in cycle
    assert "packages/bridge.py:2" in cycle


def test_existing_package_cannot_be_replaced_by_another(tmp_path):
    assert len(REQUIRED_PACKAGES) == 18
    for name in (REQUIRED_PACKAGES - {"feedback"}) | {"replacement"}:
        _write(tmp_path, f"{name}/__init__.py")
    _write(tmp_path, "replacement/path.py", "import packages.feedback")
    assert violations(scan(tmp_path)) == ["missing package: packages/feedback"]


def test_noncyclic_evaluation_detour(repo):
    _write(repo, "tools/local.py", "def run():\n    from packages import feedback")
    _write(repo, "feedback/public.py", "from packages.evaluation import api")
    errors = violations(scan(repo))
    assert any(
        "tools > feedback > evaluation" in error
        and "packages/tools/local.py:2" in error
        and "packages/feedback/public.py:1" in error
        for error in errors
    )


def test_indirect_app_dependency_reports_the_bridge(repo):
    _write(repo, "tools/entry.py", "from packages.feedback import adapter")
    _write(repo, "feedback/adapter.py", "def build():\n    from apps import run_policies")
    errors = violations(scan(repo))
    assert len(errors) == 1
    assert "tools > feedback > apps" in errors[0]
    assert "packages/tools/entry.py:1" in errors[0]
    assert "packages/feedback/adapter.py:2" in errors[0]


def test_root_reexport_cannot_hide_business_import(repo):
    _write(repo, "__init__.py", "from .evaluation import ExperimentService as Service")
    _write(repo, "tools/local.py", "from packages import Service")
    assert any("packages/__init__.py:1" in error for error in violations(scan(repo)))


def test_app_composition_cannot_bridge_to_evaluation(repo):
    _write(repo, "tools/local.py", "def run():\n    from apps.run_policies import run_policies")
    assert violations(scan(repo)) == [
        "forbidden import tools > apps: packages/tools/local.py:2 (apps.run_policies)"
    ]


@pytest.mark.parametrize(
    "call",
    [
        "__import__('packages.evaluation')",
        "importlib.import_module('packages.evaluation.models')",
        "load('..evaluation', __package__)",
    ],
)
def test_literal_dynamic_reverse_import(repo, call):
    _write(
        repo,
        "tools/local.py",
        f"""
        import importlib
        from importlib import import_module as load
        def run():
            return {call}
    """,
    )
    report = scan(repo)
    assert "tools > evaluation" not in report["eager"]["edges"]
    assert any("tools > evaluation: packages/tools/local.py:4" in e for e in violations(report))
