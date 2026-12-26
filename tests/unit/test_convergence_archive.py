"""Offline contracts for the historical entry points and their public evidence."""

import ast
import csv
import hashlib
import inspect
import json
import re
from collections import Counter
from importlib import import_module
from pathlib import Path

import pytest

from packages.agent_runtime.context.evidence_requirements import assess
from packages.core.canonical.json_hash import canonical_json_hash

ROOT = Path(__file__).resolve().parents[2]
REVIEW = ROOT / "docs/reviews/convergence-20261226"
ARCHIVE = (REVIEW / "archive.md").read_text(encoding="utf-8")


def _rows(width):
    for line in ARCHIVE.splitlines():
        if line.startswith("| V"):
            cells = [part.strip().strip("`") for part in line.strip("|").split("|")]
            if len(cells) == width:
                yield cells


def _candidates():
    with (REVIEW / "scripts.csv").open(encoding="utf-8-sig", newline="") as stream:
        return [row for row in csv.DictReader(stream) if row["主处置"] in {"归档", "待淘汰"}]


def test_index_covers_each_archive_and_compatibility_entry_once():
    candidates = _candidates()
    assert Counter(row["主处置"] for row in candidates) == {"归档": 17, "待淘汰": 1}
    paths = [row["路径"] for row in candidates]
    assert len(set(paths)) == len(paths)
    assert Counter(row[1] for row in _rows(6)) == Counter(paths)
    assert {row[0] for row in _rows(4)} == {row["归属"] for row in candidates}


@pytest.mark.parametrize("candidate", _candidates(), ids=lambda row: row["路径"])
def test_archived_import_signature_and_regression_target(candidate):
    path = candidate["路径"]
    (entry,) = [row for row in _rows(6) if row[1] == path]
    version, _, invocation, test_path, inputs, limits = entry
    assert version == candidate["归属"]
    assert inputs and limits
    assert test_path in candidate["直接导入的测试文件"].split("、")
    assert (ROOT / test_path).is_file()
    module = import_module(f"scripts.{Path(path).stem}")
    assert Path(module.__file__).resolve() == (ROOT / path).resolve(strict=True)
    name = candidate["核心符号"]
    function = getattr(module, name)
    assert callable(function)
    # Compare the documented Python call contract without pinning annotations.
    signature = inspect.signature(function)
    parameters = [
        p.replace(annotation=inspect.Parameter.empty) for p in signature.parameters.values()
    ]
    assert invocation == name + str(inspect.Signature(parameters))
    assert inspect.iscoroutinefunction(function) == (path == "scripts/ctx48_reader.py")
    tree = ast.parse((ROOT / test_path).read_text(encoding="utf-8"))
    imported = {
        f"{node.module}.{alias.name}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert imported.intersection({module.__name__, f"{module.__name__}.{name}"})


@pytest.mark.parametrize("version,link,build,digest", _rows(4))
def test_public_archive_evidence(version, link, build, digest):
    relative = re.fullmatch(r"\[.+?\]\((\.\./[\w.-]+)\)", link)
    assert relative, version
    text = (REVIEW / relative[1]).read_text(encoding="utf-8")
    if relative[1].endswith(".json"):
        assert canonical_json_hash(json.loads(text)) == digest
    else:
        assert hashlib.sha256(text.encode("utf-8")).hexdigest() == digest
    commits = re.findall(r"\b[0-9a-f]{8}\b", build)
    assert commits and all(commit in text for commit in commits)


def test_archive_distinguishes_recorded_digests_and_reproducible_inputs():
    from scripts.ctx46_calibration import probes
    from scripts.eval42_gold import VERSION

    for version, fields in (
        (43, ("primary.data_sha256", "supplement.data_sha256")),
        (44, ("long_study.dataset_digest",)),
    ):
        source = REVIEW.parent / f"context-evaluation-v{version}-results.json"
        data = json.loads(source.read_bytes())
        for field in fields:
            group, key = field.split(".")
            assert field in ARCHIVE and data[group][key] in ARCHIVE
    labels = json.loads((ROOT / "benchmarks/evaluation/ai_review_v1.json").read_bytes())
    assert canonical_json_hash(labels) == VERSION
    assert VERSION in ARCHIVE
    cases = probes()
    assert len(cases) == 48
    assert canonical_json_hash(cases) in ARCHIVE


def test_legacy_assess_is_the_runtime_export_and_distinguishes_empty_citations():
    from scripts import ctx44_sufficiency
    from scripts.ctx44_sufficiency import assess as legacy

    assert "assess" in ctx44_sufficiency.__all__
    assert legacy is assess
    routes, available = [["a", "b"], ["c"]], {"first": ["a"], "second": ["c"]}
    assert legacy(routes, available, cited=[]) == {
        "complete": True,
        "supported": False,
        "minimal": False,
        "missing": [["b"], []],
    }
    assert legacy(routes, available, ["second"])["minimal"]
    assert legacy(routes, available) == legacy(routes, available, list(available))
