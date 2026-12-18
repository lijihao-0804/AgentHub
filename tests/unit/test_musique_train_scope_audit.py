from __future__ import annotations

import json
from pathlib import Path

from benchmarks.public_rag import musique_train_scope_audit as scope_audit


def test_scope_audit_excludes_dev_id_text_and_transitive_support_bridge(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(scope_audit, "TARGETS", {3: 1, 4: 1})
    train = [
        _case("3hop__bridge_a", 3, "Bridge A", [_paragraph("Bridge", "A")]),
        _case(
            "3hop__bridge_b",
            3,
            "Bridge B",
            [_paragraph("Bridge", "A"), _paragraph("Bridge", "B")],
        ),
        _case("3hop__same_dev_text", 3, "A shared question?", [_paragraph("T", "text")]),
        _case("3hop__same_dev_id", 3, "Different question?", [_paragraph("T", "id")]),
        _case("3hop__shared_singlehop", 3, "Shared decomposition?", [_paragraph("T", "singlehop")]),
        _case("3hop__eligible", 3, "Train three-hop?", [_paragraph("T3", "unique")]),
        _case("4hop__eligible", 4, "Train four-hop?", [_paragraph("T4", "unique")]),
    ]
    dev = [
        _case("3hop__bridge_dev", 3, "Bridge DEV", [_paragraph("Bridge", "B")]),
        _case("3hop__different_text", 3, "  A SHARED question! ", [_paragraph("T", "other")]),
        _case("3hop__same_dev_id", 3, "DEV ID collision", [_paragraph("T", "dev id")]),
        _case(
            "2hop__singlehop_dev", 2, "Different decomposed question?", [_paragraph("T", "other")]
        ),
    ]
    train[4]["question_decomposition"][1]["id"] = "reused-singlehop-id"
    dev[3]["question_decomposition"][0]["id"] = "reused-singlehop-id"
    train_path, dev_path = tmp_path / "train.jsonl", tmp_path / "dev.jsonl"
    _write_jsonl(train_path, train)
    _write_jsonl(dev_path, dev)

    first = scope_audit.run(train_path, dev_path, tmp_path / "scope.json")
    second = scope_audit.run(train_path, dev_path, tmp_path / "scope-again.json")

    assert first["isolation"]["train_cases_excluded_for_dev_support_component"] == 2
    assert first["isolation"]["train_cases_excluded_for_dev_id_or_question_text"] == 2
    assert first["isolation"]["train_cases_excluded_for_shared_single_hop_decomposition_id"] == 2
    assert first["selection"]["eligible_by_hop"] == {"3": 1, "4": 1}
    assert first["selection"]["selected_by_hop"] == {"3": 1, "4": 1}
    assert first["selection"]["selected_distinct_support_components"] == 2
    assert first["selected_ids_sorted_unique_sha256"] == second["selected_ids_sorted_unique_sha256"]
    assert first["selected_cases"] == second["selected_cases"]
    assert {case["id"] for case in first["selected_cases"]} == {
        "3hop__eligible",
        "4hop__eligible",
    }
    assert all(case["group_id"].startswith("sc_") for case in first["selected_cases"])
    assert first["content_free"] is True
    assert set(first["selected_cases"][0]) == {"id", "hops", "group_id"}


def _case(case_id: str, hop_count: int, question: str, paragraphs: list[dict]) -> dict:
    return {
        "id": case_id,
        "question": question,
        "question_decomposition": [
            {"id": f"{case_id}-single-{index}"} for index in range(hop_count)
        ],
        "paragraphs": paragraphs,
    }


def _paragraph(title: str, text: str) -> dict:
    return {
        "title": title,
        "paragraph_text": text,
        "is_supporting": True,
    }


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
