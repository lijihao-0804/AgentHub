"""Every context evaluation selected by the daily command is an offline test."""

from pathlib import Path

from scripts import dev


def test_context_suite_only_uses_synthetic_unit_tests(monkeypatch):
    def inspect(task, steps, *, dry_run):
        assert task == "evaluate" and not dry_run
        (step,) = steps
        assert step[0] == "evaluate:context"
        command = step[1]
        assert command[1:3] == ["-m", "pytest"] and "not integration" in command
        selected = [p for p in command if p.endswith(".py")]
        local = sorted(
            "tests/unit/" + p.name for p in Path(__file__).parent.glob("test_ctx[0-9][0-9]_*.py")
        )
        assert sorted(selected) == local
        return 0

    monkeypatch.setattr(dev, "run", inspect)
    assert dev.main(["evaluate", "--suite", "context"]) == 0
