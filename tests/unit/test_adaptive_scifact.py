"""Synthetic fixtures only. Never open the real SciFact files."""

import hashlib
import json
from unittest.mock import patch

import pytest

from benchmarks.public_rag import adaptive_scifact as bench
from benchmarks.public_rag.data import SourceDocument


@pytest.fixture(scope="module")
def bridge():
    return bench.support._bridge()


def test_real_rankers_same_unlabelled_shortlist_and_admission(monkeypatch, bridge):
    docs = {str(i): SourceDocument(str(i), "quartz", "sand") for i in range(20)}
    docs["absent"] = SourceDocument("absent", "unrelated", "other")
    questions = {"secret1": "quartz", "secret2": "quartz"}
    labels = {"secret1": {"absent": 1}, "secret2": {"absent": 1, "1": 1}}
    monkeypatch.setattr(bench.sci, "_load", lambda: (docs, questions, labels))
    monkeypatch.setattr(bench, "_load", lambda split: bench.sci._load())
    with (
        patch.object(bridge, "budget_context", wraps=bridge.budget_context) as admit,
        patch.object(bench, "rank_adaptive", wraps=bench.rank_adaptive) as adaptive,
    ):
        result = bench.run(samples=10)
    assert [call.args[2] for call in admit.call_args_list] == [4000] * 8
    assert adaptive.call_count == 2
    for call in adaptive.call_args_list:
        assert call.args[0] == "quartz"
        assert set(call.args[1].lookup) == set(docs) - {"absent"}
        assert call.kwargs == bench.audit.CHAIN_OPTIONS
    assert result["single"]["n"] == result["multi"]["n"] == 1
    assert result["all"]["pool_miss"] == 2
    assert result["all"]["pool_hits"] == 1
    assert result["all"]["adaptive"]["complete_rate"] == 0
    pair = result["all"]["paired"]["adaptive_vs_bm25"]["complete"]
    assert pair["groups"] == 1 and not pair["inference_valid"]
    payload = json.dumps(result, allow_nan=False)
    assert not any(key in payload for key in ("secret1", "secret2", "quartz", 'absent":', "sand"))


def test_first_admitted_not_first_ranked_and_partial_budget_loss(monkeypatch, bridge):
    huge = bridge.Passage("big", "x", "甲" * 1400)
    a, b = [bridge.Passage(k, "x", k) for k in "ab"]
    pool = [huge, a, b]
    rankings = {"bm25": pool, "bridge": [b, a], "chain": [a], "adaptive": [b]}
    monkeypatch.setattr(bench, "_rank", lambda name, *_: rankings[name])
    row = bench._evaluate("x", pool, {"big", "a", "b", "missing"}, 3, 0, bridge)
    report = bench._summary([row], 10)
    assert report["bm25_first_positive"] == 1
    assert report["bm25"]["budget_degraded"] == report["bm25"]["budget_hits_lost"] == 1
    assert report["bm25"]["budget_loss"] == report["bm25"]["ranking_miss"] == 0
    assert report["bridge"]["bm25_first_displaced"] == 1
    assert report["bridge"]["bm25_first_lost"] == 0
    assert report["adaptive"]["bm25_first_positive_lost"] == 1
    assert report["adaptive"]["hit"] == report["adaptive"]["first_hit"] == 1
    assert report["adaptive"]["complete"] == 0
    assert report["chain"]["bm25_first_lost"] == 0


def test_failure_partition_and_paired_directions(monkeypatch, bridge):
    pool = [bridge.Passage("big", "x", "甲" * 1400), bridge.Passage("a", "x", "a")]
    monkeypatch.setattr(bench, "_rank", lambda name, *_: pool[1:] if name == "adaptive" else pool)
    rows = [
        bench._evaluate("x", pool, {"big"}, 0, 0, bridge),
        bench._evaluate("x", pool, {"a"}, 1, 1, bridge),
        bench._evaluate("x", [], {"outside"}, 2, 2, bridge),
    ]
    for row in rows:
        row["arms"]["bm25"]["rank_us"] = 3
        row["arms"]["adaptive"]["rank_us"] = 2
    result = bench._summary(rows, 10)
    assert result["bm25_first_delivered"] == 2
    assert result["adaptive"]["ranking_miss"] == result["bm25"]["budget_loss"] == 1
    for name in bench.ARMS:
        arm = result[name]
        assert arm["complete"] + arm["budget_loss"] + arm["ranking_miss"] == 2
        assert arm["max_bytes"] <= 4000
    pairs = result["paired"]["adaptive_vs_bm25"]
    assert pairs["rank_us"]["delta"] == -1 and pairs["rank_us"]["wins"] == 3
    assert pairs["budget_loss"]["delta"] == pytest.approx(-1 / 3)
    assert pairs["budget_loss"]["wins"] == 1
    assert pairs["complete"]["ties"] == 3
    assert bench._summary([], 10) == {"n": 0}


@pytest.mark.parametrize("bad", ["duplicate", "altered", "outside"])
def test_bad_adaptive_rank_rejected(bad, monkeypatch, bridge):
    p = bridge.Passage("a", "quartz", "sand")
    other = bridge.Passage("z" if bad == "outside" else "a", "quartz", "different")
    monkeypatch.setattr(
        bench, "rank_adaptive", lambda *_a, **_kw: [p, p] if bad == "duplicate" else [other]
    )
    with pytest.raises(ValueError, match="authorized pool"):
        bench._evaluate("quartz", [p], {"a"}, 3, 0, bridge)


def test_split_locks_and_disjoint_test(tmp_path, monkeypatch):
    monkeypatch.setattr(bench.sci, "DATA", tmp_path)
    queries = tmp_path / "queries.jsonl"
    queries.write_bytes(
        b"".join(
            json.dumps({"_id": str(i), "text": "example"}).encode() + b"\n" for i in range(300)
        )
    )
    monkeypatch.setattr(bench, "QUERIES", hashlib.sha256(queries.read_bytes()).hexdigest())
    monkeypatch.setattr(bench.sci, "_load", lambda: "train only")
    assert bench._load("train") == "train only"
    with pytest.raises(ValueError, match="Unknown"):
        bench._load("dev")
    (tmp_path / "qrels").mkdir()
    train = tmp_path / "qrels/train.tsv"
    test = tmp_path / "qrels/test.tsv"
    corpus = tmp_path / "corpus.jsonl"
    header = b"query-id\tcorpus-id\tscore\n"
    train.write_bytes(header + b"301\tdoc\t1\n")
    test.write_bytes(header + b"".join(f"{i}\tdoc\t1\n".encode() for i in range(300)))
    corpus.write_bytes(b"synthetic")
    monkeypatch.setattr(bench, "_load_corpus", lambda _: dict.fromkeys(["doc", *range(5182)]))
    for src in (train, corpus):
        monkeypatch.setitem(
            bench.sci.HASHES, src.name, hashlib.sha256(src.read_bytes()).hexdigest()
        )
    monkeypatch.setattr(bench, "TEST", hashlib.sha256(test.read_bytes()).hexdigest())
    _, questions, gold = bench._load("test")
    assert len(gold) == len(questions) == 300
    assert "questions.jsonl" not in bench._hashes("test")
    train.write_bytes(header + b"0\tdoc\t1\n")
    with pytest.raises(ValueError, match="source mismatch"):
        bench._load("test")
    monkeypatch.setitem(
        bench.sci.HASHES, train.name, hashlib.sha256(train.read_bytes()).hexdigest()
    )
    with pytest.raises(ValueError, match="overlap"):
        bench._load("test")
    queries.write_bytes(b"changed")
    for split in ("train", "test"):
        with pytest.raises(ValueError, match="queries mismatch"):
            bench._load(split)
