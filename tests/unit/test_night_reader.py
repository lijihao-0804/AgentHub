"""Synthetic contracts for the opt-in reader. No local corpus or model needed."""

import json

import pytest

from benchmarks.public_rag import night_reader as nr


@pytest.fixture
def row():
    return {
        "id": "hidden-id",
        "question": "Where was the author of Cobalt born?",
        "answer": "hidden-gold",
        "answer_aliases": ["New York"],
        "question_decomposition": ["hidden-step"],
        "paragraphs": [
            {"idx": 12, "title": "Cobalt", "paragraph_text": "Author Lee.", "is_supporting": True},
            {"idx": 38, "title": "Lee", "paragraph_text": "Born New York.", "is_supporting": True},
            {"idx": 42, "title": "Blue", "paragraph_text": "Cobalt blue.", "is_supporting": False},
        ],
    }


@pytest.mark.parametrize("method", ["direct", "guarded", "adaptive"])
def test_only_instruction_changes(row, method):
    original = nr.build_request(row, "B", retrieval=method)
    for p in row["paragraphs"]:
        del p["is_supporting"]
    blind = {"question": row["question"], "paragraphs": row["paragraphs"]}
    messages, visible = nr.build_request(blind, "C", retrieval=method)
    assert original[0][0]["content"] == nr.reader.POLICY != messages[0]["content"]
    assert original[0][1] == messages[1]
    assert visible == original[1]
    assert "hidden" not in str(messages)
    assert all(
        set(p) == {"id", "title", "body"} for p in json.loads(messages[1]["content"])["passages"]
    )


def test_oracle_fails_closed(row):
    messages, mapping = nr.build_oracle_request(row)
    assert mapping == {"P00": "12", "P01": "38"}
    assert messages[0]["content"] == nr.reader.POLICY
    row["paragraphs"][1]["paragraph_text"] = "中" * 1400
    with pytest.raises(ValueError, match="budget"):
        nr.build_oracle_request(row)


def test_citations_and_wrong_assertions(row):
    visible = {"P00": "12", "P01": "38", "P02": "42"}
    reply = '{"answer":"The New York","unanswerable":false,"cited_chunk_ids":["P00","P01"]}'
    result = nr.score_response(row, visible, reply)
    assert result["joint"] == result["answer_f1"] == result["citation_em"] == 1
    partial = nr.score_response(row, visible, reply.replace("P01", "P02"))
    assert partial["complete"] == partial["answer_em"] == partial["miscited_when_exact"] == 1
    assert partial["citation_precision"] == partial["citation_recall"] == 0.5
    assert partial["joint"] == 0
    del visible["P01"]
    wrong = nr.score_response(row, visible, reply.replace("P01", "P02").replace("York", "Delhi"))
    assert wrong["wrong_assertion_incomplete"] == 1
    assert wrong["answer_f1"] == 0.5


@pytest.mark.parametrize("ids", ['"P00","P00"', '"P10"', "false", ""])
def test_bad_citation_is_not_abstention(row, ids):
    reply = '{"answer":"New York","unanswerable":false,"cited_chunk_ids":[' + ids + "]}"
    metrics = nr.score_response(row, {"P00": "12"}, reply)
    assert metrics["answer_f1"] == metrics["valid"] == metrics["abstained"] == 0


def test_abstention_and_unknown_arm(row):
    reply = '{"answer":"","unanswerable":true,"cited_chunk_ids":[]}'
    result = nr.score_response(row, {}, reply)
    assert result["valid"] == result["abstained"] == 1
    assert result["wrong_assertion_incomplete"] == result["citation_precision"] == 0
    with pytest.raises(ValueError):
        nr.build_request(row, retrieval="oracle")


def test_exact_historical_mapping(monkeypatch):
    ids = [f"id{i}" for i in range(100)]
    scope = {"selected_query_ids": ids, "source": {"sha256": nr.support.DEV_SHA256}}
    monkeypatch.setattr(nr.subprocess, "check_output", lambda _: json.dumps(scope).encode())
    rows = [{"id": k} for k in reversed(ids)]
    assert nr.historical_indices(rows) == list(reversed(range(100)))
    assert nr.historical_indices(rows, 8) == nr.historical_indices(rows, 12)[:8]
    with pytest.raises(ValueError):
        nr.historical_indices(rows[:-1])
    with pytest.raises(ValueError):
        nr.historical_indices(rows + rows[:1])


def test_conditional_denominators(row):
    from benchmarks.public_rag.night_reader_diagnostics import by_hop

    reply = '{"answer":"York","unanswerable":false,"cited_chunk_ids":["P00"]}'
    partial = nr.score_response(row, {"P00": "38"}, reply)
    invalid = nr.score_response(row, {"P00": "38", "P01": "12"}, "")
    result = by_hop([(2, partial), (3, invalid)])
    assert result["all"]["wrong_assertion_given_incomplete"] == 1
    assert result["all"]["invalid_given_complete"] == 1
    assert result["all"]["wrong_assertions_given_complete"] == 0
    assert result["2"]["em_given_complete"] is None
    assert result["4"]["n"] == 0 and result["4"]["answer_em"] is None


def test_span_only_no_repair(row):
    from benchmarks.public_rag.night_reader_diagnostics import score_span_ablation

    visible = {"P00": "38"}
    reply = '{"answer":"New York (city)","unanswerable":false,"cited_chunk_ids":["P00"]}'
    assert nr.score_response(row, visible, reply)["answer_em"] == 0
    assert score_span_ablation(row, visible, reply)["answer_em"] == 1
    assert score_span_ablation(row, {}, reply)["valid"] == 0


def test_prompt1_is_exact_old_arm(row):
    assert nr.build_request(row, "C") == nr.build_request(row, "prompt1")
    assert nr.build_request(row) == nr.build_request(row, "B", retrieval="guarded")


@pytest.mark.parametrize("strategy", ["linked", "protected"])
def test_linked_keeps_budget_and_ignores_labels(row, strategy):
    row["paragraphs"].extend(
        {"idx": i, "title": title, "paragraph_text": body, "is_supporting": False}
        for i, (title, body) in enumerate(
            [
                ("Lee Jones", "An author in Ireland."),
                ("Lee Park", "A park in New York."),
                ("Cobalt town", "Cobalt " * 650),
                ("Writer", "Where and when?"),
            ]
        )
    )
    messages, visible = nr.build_request(row, retrieval=strategy)
    assert messages[0]["content"] == nr.reader.POLICY
    items = json.loads(messages[1]["content"])["passages"]
    assert len(json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode()) <= 4000
    assert len(visible) == len(items) <= 4
    assert "2" not in visible.values()
    for p in row["paragraphs"]:
        del p["is_supporting"]
    assert nr.build_request(row, retrieval=strategy) == (messages, visible)


def test_linked_recovers_accented_title_without_label():
    from types import SimpleNamespace

    from benchmarks.public_rag.night_reader_linked import select

    rows = [
        SimpleNamespace(key=str(i), title=title, body="Town.")
        for i, title in enumerate(["Hills", "Water", "Golf", "Rain", "Lâm Thao District"])
    ]
    chosen = select("In what region is Lam Thao District?", rows, rows[:4])
    assert rows[-1] in chosen and len(chosen) == 4
    assert select("In what region is Lam Thao District?", rows[::-1], rows[:4]) == chosen
    assert select("??", rows, rows[:4]) == rows[:4]


def test_calibration_groups(monkeypatch):
    rows = [
        {"question": f"case{i}", "paragraphs": [], "question_decomposition": [0] * (2 + i % 3)}
        for i in range(60)
    ]
    rows[21]["question"] = rows[0]["question"]
    monkeypatch.setattr(nr, "historical_indices", lambda _: [0])
    monkeypatch.setattr(nr, "dev_indices", lambda *_: [1, 2])
    picked = nr.calibration_indices(rows, 10)
    assert len(set(picked)) == 30 and not {0, 1, 2, 21}.intersection(picked)
    assert nr.calibration_indices(rows) == picked[:24]
    assert [i % 3 for i in picked] == [0, 1, 2] * 10
    with pytest.raises(ValueError):
        nr.calibration_indices(rows, 11)
