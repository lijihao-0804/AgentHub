from pathlib import Path
from textwrap import dedent

from scripts.architecture_dependencies import scan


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
