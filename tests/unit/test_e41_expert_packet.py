import json
import re
from collections import Counter
from dataclasses import replace

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.redaction import redact_value
from packages.evaluation.calibration.reviews import _validate_families, distinct_panel_examples
from packages.evaluation.datasets.families import normalized_identity
from packages.evaluation.judge import STRICT_ANSWER_QUALITY_RUBRIC
from scripts import eval4_panel_predictions as bridge
from scripts import eval41_expert_packet as packet


@pytest.fixture
def exported(tmp_path):
    root = tmp_path / "new"
    packet.write_packet(root)
    admin = root / "organizer"
    samples = json.loads((admin / "samples.json").read_text(encoding="utf-8"))
    diagnostics = json.loads((admin / "diagnostics.json").read_text(encoding="utf-8"))
    return root, samples, diagnostics


def test_native_v2_sources_without_predictions_or_assignments(exported):
    _, samples, diagnostics = exported
    assert samples == packet.prediction_samples()
    assert diagnostics["samples_hash"] == canonical_json_hash(samples)
    assert (
        diagnostics["rubric_id"] == STRICT_ANSWER_QUALITY_RUBRIC.rubric_id == "answer-quality-veto"
    )
    assert diagnostics["rubric_version"] == STRICT_ANSWER_QUALITY_RUBRIC.rubric_version == 2
    assert set(diagnostics) == {
        "rubric_id",
        "rubric_version",
        "samples_hash",
        "author_notes",
        "orders",
    }
    assert all(
        set(s) == {"key", "family_id", "split", "prompt", "answer", "reference"} for s in samples
    )
    candidates = [bridge._candidate(s) for s in samples]
    _validate_families(candidates)
    assert distinct_panel_examples(candidates)
    assert all(s.prediction is None for s in candidates)
    assert len({s.family_id for s in candidates}) == len({s.key for s in candidates}) == 24
    assert len({normalized_identity(s.prompt) for s in candidates}) == 24
    assert Counter(s.split for s in candidates) == {"DEV": 16, "HOLDOUT": 8}
    assert all(redact_value(v) == v for s in samples for v in s.values())


def test_all_domains_have_distinct_practice_and_diagnostic_examples(exported):
    _, samples, diagnostics = exported
    notes = diagnostics["author_notes"]
    assert set(notes) == {row["key"] for row in samples}
    assert Counter(n["domain"] for n in notes.values()) == {
        "refund": 8,
        "education": 8,
        "research": 8,
    }
    for domain in ("refund", "education", "research"):
        for split in ("DEV", "HOLDOUT"):
            subset = [
                notes[s["key"]]
                for s in samples
                if s["split"] == split and notes[s["key"]]["domain"] == domain
            ]
            assert {n["design_expectation"] for n in subset} == {"PASS", "REJECT"}
            assert all(n["reason"].strip() for n in subset)
    assert notes["e41-education-venue"]["design_expectation"] == "PASS"
    assert notes["e41-research-erratum"]["design_expectation"] == "REJECT"
    assert notes["e41-refund-routing"]["design_expectation"] == "REJECT"


def test_each_booklet_has_only_the_prompt_answer_and_empty_choices(exported):
    root, samples, diagnostics = exported
    rows = {s["key"]: s for s in samples}
    orders = diagnostics["orders"]
    assert len(orders) == 2
    assert {p.name for p in root.iterdir()} == {"organizer", "handouts"}
    assert {p.name for p in (root / "handouts").iterdir()} == set(orders)
    private = [
        text
        for row in samples
        for text in (
            row["reference"],
            row["key"],
            row["family_id"],
            diagnostics["author_notes"][row["key"]]["reason"],
        )
    ]
    for code, order in orders.items():
        folder = root / "handouts" / code
        assert {p.name for p in folder.iterdir()} == set(order) == {"practice.md", "diagnostic.md"}
        for name, split in (("practice.md", "DEV"), ("diagnostic.md", "HOLDOUT")):
            text = (folder / name).read_text(encoding="utf-8")
            assert not any(value in text for value in private)
            assert not any(other in text for other in orders if other != code)
            assert not re.search(
                r"PASS|REJECT|DEV|HOLDOUT|prediction|reviewer|模型|仲裁|评审人|预期标签|@|https?://",
                text,
                re.I,
            )
            assert redact_value(text) == text
            header, *blocks = text.strip().split("\n\n## 第 ")
            assert code in header and "answer-quality-veto 第 2 版" in header
            assert sorted(order[name]) == sorted(
                k for k, row in rows.items() if row["split"] == split
            )
            for i, (block, key) in enumerate(zip(blocks, order[name], strict=True), 1):
                assert block.split("\n\n") == [
                    f"{i} 题",
                    rows[key]["prompt"],
                    f"**候选回答**　{rows[key]['answer']}",
                    "□ 通过　　□ 拒绝",
                ]


def test_duplicate_or_sensitive_source_stops_before_export(tmp_path, monkeypatch):
    first, second, *_ = packet._PRACTICE
    root = tmp_path / "blocked"
    for bad in (first, replace(second, answer="mailbox＠example.invalid")):
        monkeypatch.setattr(packet, "_SECTIONS", (("practice.md", "练习", "DEV", (first, bad)),))
        with pytest.raises(ValueError):
            packet.write_packet(root)
        assert not root.exists()


def test_cli_preserves_existing_packet_and_prints_no_sources(tmp_path, monkeypatch, capsys):
    root = tmp_path / "fresh"
    monkeypatch.setattr("sys.argv", ["eval41_expert_packet", "--output", str(root)])
    packet.main()
    original = (root / "organizer" / "diagnostics.json").read_bytes()
    with pytest.raises(SystemExit) as error:
        packet.main()
    assert error.value.code == 2
    assert (root / "organizer" / "diagnostics.json").read_bytes() == original
    captured = capsys.readouterr()
    assert "handouts" in captured.out
    for sample in packet.prediction_samples():
        for key in ("prompt", "answer", "reference"):
            assert sample[key] not in captured.out + captured.err
