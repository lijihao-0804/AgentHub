"""Exercise local E4 selection without launching a worker or opening any dataset."""

import subprocess
import sys
from pathlib import Path

import pytest

from scripts import dev
from scripts.devtools import test_plan


@pytest.mark.parametrize(
    "args,label",
    [
        (["test", "--scope", "evaluation"], "unit:evaluation"),
        (["evaluate", "--suite", "evaluation"], "evaluate:evaluation"),
    ],
)
def test_offline_plan_is_explicit_and_unit_only(monkeypatch, args, label):
    def inspect(task, steps, *, dry_run):
        assert task == args[0] and not dry_run
        (step,) = steps
        assert step[0] == label
        command = step[1]
        assert command[:6] == [
            sys.executable,
            "-m",
            "pytest",
            "--tb=short",
            "-m",
            "not integration",
        ]
        targets = command[6:]
        assert len(targets) == len(set(targets))
        assert set(targets) == {f"tests/unit/test_{name}.py" for name in test_plan.EVALUATION}
        for path in targets:
            assert Path(path).parent.as_posix() == "tests/unit"
            assert Path(path).name.startswith("test_e4_")
            assert (test_plan.ROOT / path).is_file()
        assert {
            "tests/unit/test_e4_controls.py",
            "tests/unit/test_e4_review_matrix.py",
            "tests/unit/test_e4_cross_domain.py",
            "tests/unit/test_e4_closed_report.py",
            "tests/unit/test_e4_dialog_continuity.py",
            "tests/unit/test_e4_source_closure.py",
            "tests/unit/test_e4_pair_goals.py",
            "tests/unit/test_e4_factorial.py",
            "tests/unit/test_e4_proof_policy.py",
            "tests/unit/test_e4_history.py",
            "tests/unit/test_e4_history_lab.py",
            "tests/unit/test_e4_panel_capacity.py",
            "tests/unit/test_e4_code_receipt.py",
        } <= set(targets)
        assert not any(
            word in path
            for path in targets
            for word in (
                "holdout",
                "sealed",
                "docker",
                "live",
                "wiki_variant",
                "hybrid_attribution",
            )
        )
        return 0

    monkeypatch.setattr(dev, "run", inspect)
    assert dev.main(args) == 0


def test_dry_run_and_input_refusal_do_not_dispatch(monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected dispatch"))
    run = dev.run

    def inspect(task, steps, *, dry_run):
        assert dry_run
        assert steps[0][1].count("tests/unit/test_e4_review_matrix.py") == 1
        return run(task, steps, dry_run=dry_run)

    monkeypatch.setattr(dev, "run", inspect)
    for args in (["test", "--scope", "evaluation"], ["evaluate", "--suite", "evaluation"]):
        assert dev.main([*args, "--dry-run"]) == 0
        output = capsys.readouterr().out
        assert f"pytest tests/unit/ targets={len(test_plan.EVALUATION)}" in output
        assert "test_e4_review_matrix.py" not in output
    with pytest.raises(SystemExit) as exc:
        dev.main(["evaluate", "--suite", "evaluation", "--input", "unused.json"])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "path",
    [
        "scripts/eval4_new_check.py",
        "packages/evaluation/closed_report.py",
        "packages/evaluation/cross_domain.py",
        "packages/evaluation/environments/ops_health.py",
    ],
)
def test_evaluation_changes_merge_with_direct_tests(path):
    unit = "tests/unit/test_e4_review_matrix.py"
    scopes, direct = test_plan.select({path, unit, "docs/example.md"})
    assert scopes == {"evaluation", "docs"}
    docs, step = test_plan.plan(scopes, direct)
    assert docs[1] == [sys.executable, "-m", "scripts.convergence_docs", "docs/example.md"]
    assert "docs/example.md" not in step[1]
    assert step[1].count(unit) == 1


@pytest.mark.parametrize(
    "shared",
    [
        "scripts/eval4_permissions.py",
        "scripts/eval4_gateway.py",
        "scripts/eval4_public_bytes.py",
        "packages/evaluation/execution_contract.py",
        "packages/evaluation/models.py",
        "packages/evaluation/metrics.py",
        "packages/evaluation/runner.py",
        "apps/api/schemas/evaluation.py",
        "scripts/unmapped.py",
    ],
)
def test_shared_files_still_expand_selection(shared):
    assert test_plan.select({"scripts/eval4_controls.py", shared}) == ({"all"}, set())


@pytest.mark.parametrize("path", ["scripts/dev.py", "scripts/devtools/test_plan.py"])
def test_devtools_selection_includes_its_own_regression(path):
    (step,) = test_plan.plan(*test_plan.select({path, "tests/unit/test_ctx43_devtools.py"}))
    for name in ("devtools", "e4_devtools", "ctx43_devtools"):
        assert step[1].count(f"tests/unit/test_{name}.py") == 1
    assert "tests/unit/test_convergence_plan.py" in step[1]
