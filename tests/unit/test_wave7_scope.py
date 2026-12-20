from __future__ import annotations

import json

from benchmarks.experiments.e4_rag_e2e import wave7_scope


def _row(query_id: str, question: str, title: str, text: str, hop: int, component: int) -> dict:
    return {
        "id": query_id,
        "question": question,
        "question_decomposition": [{"id": component * 10 + i} for i in range(hop)],
        "paragraphs": [{"title": title, "paragraph_text": text, "is_supporting": True}],
    }


def test_uses_full_dev_and_prior_scope_and_reports_exhausted_hop4(tmp_path):
    train = [
        _row(
            f"{hop}hop__{component}_{i}",
            f"unique question {hop} {component} {i}",
            f"t{component}",
            f"p{component}",
            hop,
            component,
        )
        for hop in (2, 3, 4)
        for component in range(1, 5)
        for i in range(2)
    ]
    dev = [_row("dev__999", "Dev question", "dev title", "dev passage", 2, 90)]
    train_path, dev_path, prior_path = (
        tmp_path / name for name in ("train.jsonl", "dev.jsonl", "scope.json")
    )
    train_path.write_text("\n".join(json.dumps(row) for row in train) + "\n", encoding="utf-8")
    dev_path.write_text(json.dumps(dev[0]) + "\n", encoding="utf-8")
    prior_path.write_text(
        json.dumps({"selected_cases": [{"id": "4hop__4_0", "hops": 4, "group_id": "ignored"}]}),
        encoding="utf-8",
    )
    result = wave7_scope.build_scope(train_path, dev_path, prior_path)
    assert result["prior_manifest"]["selected_case_count"] == 1
    assert result["isolation_audit"]["selected_prior_group_overlap"] == 0
    assert result["isolation_audit"]["selected_prior_decomposition_overlap"] == 0
    assert result["isolation_audit"]["selected_dev_group_overlap"] == 0
