"""Optional MuSiQue reader comparisons. No provider, persistence or default changes."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from benchmarks.public_rag import chain_reader as reader
from benchmarks.public_rag import full_support_audit as support
from benchmarks.public_rag.experimental.attributed_reader import validate_reader_answer
from benchmarks.public_rag.night_reader_linked import select
from benchmarks.public_rag.night_reader_robust import select as protect_first

DEV = Path("data/external/rag-public-20261021/musique/extracted/data/musique_ans_v1.0_dev.jsonl")
SCOPE_BLOB = "fdcbe1638052aa013ded025f3bef3ba00e5dd65b"
RETRIEVERS = {
    "direct": "bm25",
    "adaptive": "adaptive",
    "guarded": "guarded",
    "linked": "linked",
    "protected": "protected",
}
POLICIES = {
    "B": reader.POLICY,
    "C": reader.POLICY
    + """
Before answering, silently identify the requested attribute and its subject.
Resolve nested descriptions one link at a time using titles and text. Check namesakes,
relation direction, dates and which of several values the question asks for.
Verify the links back from the final value. Cite the connecting passages too.
Return only the shortest precise answer span, not an intermediate entity or explanation.
Do not fill a missing link from memory. Follow the JSON format above.""",
}


POLICIES["prompt1"] = POLICIES["C"]


def load_dev() -> list[dict]:
    data = DEV.read_bytes()
    if hashlib.sha256(data).hexdigest() != support.DEV_SHA256:
        raise ValueError("expected unmodified MuSiQue-Ans v1.0 dev")
    return [json.loads(line) for line in data.splitlines()]


def dev_indices(rows: list[dict], per_hop: int = 8) -> list[int]:
    return reader.sample(rows, per_hop)


def historical_indices(rows: list[dict], n: int = 100) -> list[int]:
    """Resolve the immutable E4.5 confirmation scope to dev positions by exact ID."""
    if type(n) is not int or not 1 <= n <= 100:
        raise ValueError("expected 1..100")
    scope = json.loads(subprocess.check_output(["git", "cat-file", "blob", SCOPE_BLOB]))
    ids = scope["selected_query_ids"]
    positions = {row["id"]: i for i, row in enumerate(rows)}
    if (
        scope["source"]["sha256"] != support.DEV_SHA256
        or len(rows) != len(positions)
        or len(ids) != 100
        or len(set(ids)) != 100
        or not positions.keys() >= set(ids)
    ):
        raise ValueError("missing or ambiguous historical ID")
    if n < 100:
        ids = sorted(ids, key=lambda k: hashlib.sha256(("night28/a1/" + k).encode()).digest())
    return [positions[k] for k in ids[:n]]


def calibration_indices(rows: list[dict], per_hop: int = 8) -> list[int]:
    """Interleave unseen-by-tuning groups from already public dev. Never a formal test."""
    if type(per_hop) is not int or not 1 <= per_hop <= 10:
        raise ValueError("expected 1..10 per hop")
    groups = support._groups(rows)
    used = {groups[i] for i in historical_indices(rows) + dev_indices(rows, 6)}
    strata = []
    for hop in (2, 3, 4):
        picks = []
        eligible = (i for i, r in enumerate(rows) if len(r["question_decomposition"]) == hop)
        for i in sorted(
            eligible, key=lambda i: hashlib.sha256(f"night28/calibration/{i}".encode()).digest()
        ):
            if groups[i] not in used:
                used.add(groups[i])
                picks.append(i)
                if len(picks) == 10:
                    break
        if len(picks) != 10:
            raise ValueError("missing calibration groups")
        strata.append(picks[:per_hop])
    return [i for triplet in zip(*strata, strict=True) for i in triplet]


def _pool(row: dict, bridge) -> list:
    return [
        bridge.Passage(str(p["idx"]), p["title"], p["paragraph_text"]) for p in row["paragraphs"]
    ]


def _messages(policy: str, payload: str) -> list[dict[str, str]]:
    return [{"role": "system", "content": policy}, {"role": "user", "content": payload}]


def build_request(
    row: dict, arm: str = "B", *, retrieval: str = "guarded"
) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Only question and public passage fields are available to ranking and generation."""
    if arm not in POLICIES or retrieval not in RETRIEVERS:
        raise ValueError("unknown reader or retriever")
    bridge = support._bridge()
    if retrieval in {"linked", "protected"}:
        pool = _pool(row, bridge)
        q = row["question"]
        base = reader.rank_guarded(q, bridge.LocalIndex(pool), **reader.CHAIN_OPTIONS)
        rank = select if retrieval == "linked" else protect_first
        selected = rank(q, pool, base, limit=support.LIMIT, cap=support.CAP)
        return _render_exact(bridge, q, selected, POLICIES[arm])
    payload, visible = reader.render(
        bridge, row["question"], _pool(row, bridge), RETRIEVERS[retrieval]
    )
    return _messages(POLICIES[arm], payload), visible


def build_oracle_request(row: dict) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Development diagnostic only. Never silently drop a gold passage or expand the cap."""
    bridge = support._bridge()
    pool = _pool(row, bridge)
    gold = [p for p, raw in zip(pool, row["paragraphs"], strict=True) if raw["is_supporting"]]
    if not 1 <= len(gold) <= support.LIMIT or len({p.key for p in pool}) != len(pool):
        raise ValueError("invalid oracle pool")
    return _render_exact(bridge, row["question"], gold, reader.POLICY)


def _render_exact(bridge, question, passages, policy):
    records = [
        {"id": f"P{i:02d}", "title": p.title, "body": p.body} for i, p in enumerate(passages)
    ]
    kept, meta = bridge.budget_context(question, records, support.CAP)
    if kept != records or meta["status"] != "ADMITTED" or meta["evidence_bytes"] > support.CAP:
        raise ValueError("evidence exceeds budget")
    payload = json.dumps(
        {"question": question, "passages": kept}, ensure_ascii=False, separators=(",", ":")
    )
    return _messages(policy, payload), {
        r["id"]: p.key for r, p in zip(records, passages, strict=True)
    }


def score_response(row: dict, visible: dict[str, str], reply: str) -> dict:
    """Strict Close31 scoring plus ID precision/recall and conditional failure indicators."""
    pool = {str(p["idx"]) for p in row["paragraphs"]}
    if len(pool) != len(row["paragraphs"]) or not pool.issuperset(visible.values()):
        raise ValueError("invalid evidence binding")
    gold = {str(p["idx"]) for p in row["paragraphs"] if p["is_supporting"]}
    answers = [row["answer"], *row.get("answer_aliases", [])]
    scores = reader.score(reply, visible, gold, answers, zh=False)
    cited = set()
    if scores["valid"]:
        parsed = validate_reader_answer(reply, [{"chunk_id": k} for k in visible])
        cited = {visible[k] for k in parsed["cited_chunk_ids"]}
    hits = len(cited & gold)
    return {
        **scores,
        "citation_precision": hits / len(cited) if cited else 0.0,
        "citation_recall": hits / len(gold),
        "wrong_assertion_incomplete": int(
            scores["answered_incomplete"] and not scores["answer_em"]
        ),
    }
