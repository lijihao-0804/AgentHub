"""E3 support-optimization experiment scaffold."""

from pathlib import Path
from typing import Any


def load_independent_cases(path: Path) -> list[dict[str, Any]]:
    """Load validated independent acceptance cases from their frozen JSON file."""
    from benchmarks.experiments.e3_support_optimization.independent_dataset import (
        load_independent_cases as _load,
    )

    return _load(path)

__all__ = ["load_independent_cases"]
