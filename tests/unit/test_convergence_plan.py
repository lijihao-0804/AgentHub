"""Exercise selection without accessing a real index or dispatching checks."""

import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import dev
from scripts.devtools import doctor, test_plan

PROVIDER = "packages/model_gateway/adapters/openai_compatible/providers/deepseek.py"


@pytest.mark.parametrize(
    "args,index,work,untracked,committed,labels",
    [
        (["--changed"], "D", "", True, "", ["docs", "unit:all", *test_plan.WEB]),
        (["--staged"], "D", "", True, "", ["docs", "unit:all", *test_plan.WEB]),
        (["--changed"], "", "D", False, "", ["docs", "unit:all", *test_plan.WEB]),
        (["--changed"], "move", "", False, "", ["docs", "unit:all", *test_plan.WEB]),
        (
            ["--changed", "--base", "main"],
            "A",
            "",
            False,
            "D",
            ["docs", "unit:all", *test_plan.WEB],
        ),
        (["--staged"], "M", "D", True, "", ["unit:provider", "test_stream_timing"]),
        (["--changed"], "", "M", False, "", ["unit:provider", "test_stream_timing"]),
        (["--changed"], "doc-delete", "", False, "", ["docs"]),
    ],
)
def test_git_layers(monkeypatch, args, index, work, untracked, committed, labels):
    calls = []
    path = PROVIDER.encode() + b"\0"

    def git(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == "merge-base":
            assert cmd[2:] == ["--", "HEAD", "main"] and kwargs["text"]
            return "fork\n"
        if cmd[1] == "ls-files":
            return path if untracked else b""
        assert cmd[:5] == ["git", "diff", "--name-status", "-z", "--no-renames"]
        layer = {
            ("--cached", "HEAD", "--"): index,
            ("fork", "HEAD", "--"): committed,
            ("--",): work,
        }[tuple(cmd[5:])]
        if layer == "move":
            return b"D\0" + path + b"A\0docs/new name.md\0"
        if layer == "doc-delete":
            return b"D\0docs/old.md\0"
        return layer.encode() + b"\0" + path if layer else b""

    def inspect(action, steps, *, dry_run):
        assert action == "test" and dry_run
        assert [label for label, _ in steps] == labels
        if index in {"move", "doc-delete"}:
            assert steps[0][1][-1] == (
                "docs/old.md" if index == "doc-delete" else "docs/new name.md"
            )
        return 0

    monkeypatch.setattr(subprocess, "check_output", git)
    monkeypatch.setattr(dev, "run", inspect)
    assert dev.main(["test", *args, "--dry-run"]) == 0
    if "--staged" in args:
        assert len(calls) == 1 and "--cached" in calls[0]
    if committed:
        assert any("fork" in cmd for cmd in calls)


def test_document_only_and_mixed_changes():
    docs = {"README.md", "docs/note.rst", "docs/data.json", "docs/table.csv"}
    check = ("docs", [sys.executable, "-m", "scripts.convergence_docs", *sorted(docs)])
    assert list(test_plan.plan(*test_plan.select(docs))) == [check]
    first, unit, *web = test_plan.plan(*test_plan.select(docs | {"scripts/unknown.py"}))
    assert first == check and unit[0] == "unit:all"
    assert [item[0] for item in web] == list(test_plan.WEB)
    assert not docs.intersection(unit[1])


@pytest.mark.parametrize(
    "path",
    [
        "docs/screenshots/demo.PNG",
        "docs/screenshots/mobile.webp",
        "docs/screenshots/answer.jpg",
        "docs/reviews/evidence/context-memory-m1-20261026/static-checks.txt",
        "docs/reviews/evidence/run/acceptance-junit.xml",
        "docs/reviews/evidence/run/acceptance-stdout.log",
    ],
)
def test_document_assets_are_checked_even_when_deleted(path):
    files = test_plan.Changes()
    files.add(path)
    for removed in (False, True):
        if removed:
            files.deleted.add(path)
        assert list(test_plan.plan(*test_plan.select(files))) == [
            ("docs", [sys.executable, "-m", "scripts.convergence_docs", path])
        ]


@pytest.mark.parametrize(
    "path",
    [
        "docs/package.json",
        "docs/demo/tsconfig.json",
        "docs/runtime.json",
        "docs/settings.json",
        "docs/requirements-dev.txt",
        "docs/config/local.json",
        "docs/runtime-config.json",
        "docs/config.prod.json",
        "docs/config/routes.csv",
        "docs/build.py",
        "docs/reviews/example.js",
        "docs/run.cjs",
        "docs/index.html",
        "docs/settings.xml",
        "docs/config.yaml",
        "requirements.txt",
        "config.json",
    ],
)
def test_configuration_and_source_are_not_documents(path):
    assert test_plan.select({path}) == ({"all"}, set())
    assert test_plan.select({path, "docs/demo.png"}) == ({"docs", "all"}, {"docs/demo.png"})


@pytest.mark.parametrize(
    "path",
    [
        *(f"scripts/ctx{i}_example.py" for i in range(43, 51)),
        "scripts/eval41_example.py",
        "scripts/eval42_example.py",
        "scripts/ctx_block_plan.py",
        "scripts/ctx_protocol_shared.py",
        "scripts/convergence_retrieval.py",
        "packages/agent_runtime/context/evidence_shadow.py",
        "apps/api/voice_grant.py",
    ],
)
def test_shared_or_unmapped_modules_expand(path):
    assert test_plan.select({path}) == ({"all"}, set())


@pytest.mark.parametrize(
    "path,target",
    [
        ("scripts/eval4_agentprocess.py", "public_bytes"),
        ("scripts/eval4_expertqa.py", "public_bytes"),
        ("scripts/coach_project_check.py", "project_target"),
        ("apps/api/coach_runtime.py", "project_replay"),
        ("packages/voice/practice.py", "practice_transport"),
        ("apps/api/routes/voice.py", "proof_socket"),
    ],
)
def test_incremental_selection_includes_new_regressions(path, target):
    unit, *_ = test_plan.plan(*test_plan.select({path}))
    assert unit[1].count(f"tests/unit/test_convergence_{target}.py") == 1


@pytest.mark.parametrize("missing", [None, "python", "git", "node", "typescript", "pytest"])
def test_doctor_offline(monkeypatch, missing):
    monkeypatch.setattr(
        doctor, "sys", SimpleNamespace(version_info=(3, 11 if missing == "python" else 12))
    )

    def which(name):
        tool = {"git": "git", doctor.NODE: "node"}[name]
        return None if missing == tool else name

    class Root:
        def __truediv__(self, path):
            assert path in {".git", "apps/web/node_modules/typescript/package.json"}
            return SimpleNamespace(exists=lambda: True, is_file=lambda: missing != "typescript")

    monkeypatch.setattr(doctor, "shutil", SimpleNamespace(which=which))
    monkeypatch.setattr(doctor, "find_spec", lambda name: None if missing == name else object())
    monkeypatch.setattr(doctor, "ROOT", Root())
    assert doctor.main() == int(missing is not None)
