"""A public-data ablation: freeze one retrieval, vary only answer construction.

Run each arm with the same final output budget. Reattach original references
only for scoring. There is no provider or live collection code here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from benchmarks.public_rag import chain_reader, night_reader
from benchmarks.public_rag.answer_projection import Projection, Reading
from benchmarks.public_rag.experimental.attributed_reader import validate_reader_answer
from scripts.ctx43_budget import admit


@dataclass(frozen=True, slots=True, repr=False)
class Pair:
    reading: Reading
    source_keys: tuple[str, ...]

    @classmethod
    def select(cls, question: str, documents: list[dict], *, all_visible: bool = False) -> Pair:
        """Rank the pool once, or admit the entire supplied counterfactual window."""
        if (
            type(question) is not str
            or not question.strip()
            or type(documents) is not list
            or not documents
            or type(all_visible) is not bool
        ):
            raise ValueError("Invalid public reader input")
        if any(
            type(d) is not dict
            or d.keys() != {"idx", "title", "paragraph_text"}
            or type(d["idx"]) is not int
            or type(d["title"]) is not str
            or type(d["paragraph_text"]) is not str
            for d in documents
        ):
            raise ValueError("Only blind passages with integer indices are accepted")
        if len({p["idx"] for p in documents}) != len(documents):
            raise ValueError("Duplicate index")
        payload = dict(question=question, paragraphs=documents)
        if all_visible:
            bridge = night_reader.support._bridge()
            pool = night_reader._pool(payload, bridge)
            if len(pool) != len(documents) or len(pool) > night_reader.support.LIMIT:
                raise ValueError("A paired sufficiency check cannot drop a passage")
            messages, aliases = night_reader._render_exact(
                bridge, question, pool, night_reader.POLICIES["C"]
            )
        else:
            messages, aliases = night_reader.build_request(payload, "C", retrieval="linked")
        data = json.loads(messages[-1]["content"])
        records = [dict(id=p["id"], title=p["title"], text=p["body"]) for p in data["passages"]]
        keys = tuple(str(aliases[p["id"]]) for p in records)
        if (
            data["question"] != question
            or len(set(keys)) != len(keys)
            or not set(keys) <= {str(p["idx"]) for p in documents}
        ):
            raise ValueError("Reader window mismatch")
        return cls(Reading.prepare(question, records), keys)

    def visible(self) -> dict[str, str]:
        return {
            entry[0]: key for entry, key in zip(self.reading.records, self.source_keys, strict=True)
        }

    def messages(self, arm: str, *, window: int, reserve: int) -> list[dict]:
        if arm == "projected":
            return self.reading.messages(window=window, reserve=reserve)
        if arm != "C":
            raise ValueError("Unknown arm")
        payload = dict(
            question=self.reading.question,
            passages=[dict(id=i, title=t, body=b) for i, t, b in self.reading.records],
        )
        messages = night_reader._messages(
            night_reader.POLICIES["C"],
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
        return admit(messages, window=window, reserve=reserve)[0]

    def finish(self, arm: str, text: str, *, stopped: bool) -> Projection:
        if stopped is not True or type(text) is not str or not text.strip():
            raise ValueError("No complete inference")
        if arm == "projected":
            return self.reading.finish(text, stopped=stopped)
        if arm != "C":
            raise ValueError("Unknown arm")
        validate_reader_answer(text, [{"chunk_id": i} for i in self.visible()])
        return Projection(text, "original")


def score_observation(
    reply: str | None, visible: dict[str, str], *, answers: list[str], support: set[str]
):
    """An invalid output receives neither answering nor abstention credit."""
    if not visible or len(set(visible.values())) != len(visible):
        raise ValueError("Missing or ambiguous sources")
    if support or answers:
        if not support or not answers or not all(type(a) is str and a.strip() for a in answers):
            raise ValueError("An answerable task requires both references")
        return chain_reader.score(reply or "", visible, support, answers, zh=False)
    try:
        result = validate_reader_answer(reply or "", [{"chunk_id": key} for key in visible])
    except (ValueError, TypeError, RecursionError):
        return dict(valid=0, abstained=0, answered_incomplete=0)
    return dict(
        valid=1,
        abstained=int(result["unanswerable"]),
        answered_incomplete=int(not result["unanswerable"]),
    )
