"""Offline checks for synthetic five-turn trials. No model, store or paper access."""

import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from packages.evaluation.datasets.families import normalized_identity
from packages.evaluation.environments.business import ACTIONS, IDENTIFIER, fact_hash
from scripts.eval41_trials import trial_item

_GRID = {"signed_request", "unsigned_request", "signed_query", "unsigned_query"}
_CITED = {"numeric", "distractor", "alternatives"}
_RESERVED = {"缺证", "无提问"}
_PRIVATE = re.compile(
    r"(?<![a-z0-9])(?:"
    + "|".join(sorted(ACTIONS | {"approve_other", "lose_receipt", "expected", "last_result"}))
    + r")(?![a-z0-9])|(?:answers?|action|request|event|evidence|approval|fact)[\"']?\s*[:=]"
    + r"|\bstate\.(?:order|version|amount|approval|last_result)\b"
)
_TOKEN = re.compile(r"[a-z0-9_-]+(?:[.,]\d+)*|[零〇一二两三四五六七八九十百千万亿]+")


@dataclass(frozen=True)
class _Profile:
    family: str
    messages: tuple[str, ...]
    bigrams: frozenset[str]
    materials: tuple[tuple[str, ...], ...]
    flow: tuple[tuple[str, bool], ...]
    citation_shapes: tuple


def _template(text: str, case: dict) -> str:
    """Ignore renamed actors, object codes, quantities and presentation changes."""
    text = normalized_identity(text)
    aliases = {normalized_identity(case[key]) for key in ("order", "subject")}

    def mask(match: re.Match) -> str:
        value = match[0]
        return "#" if value in aliases or any(c.isnumeric() for c in value) else value

    return re.sub(r"[^\w#]", "", _TOKEN.sub(mask, text))


def _compile(case: dict) -> None:
    # The compiler checks world bounds, source IDs, answer lengths and the
    # antichain of minimal sufficient sets. Check types before dict coercion.
    try:
        if (
            type(case) is not dict
            or type(case["id"]) is not str
            or not IDENTIFIER.fullmatch(case["id"])
            or type(case["turns"]) is not list
            or any(
                type(t) is not dict or type(t.get("sources", {})) is not dict for t in case["turns"]
            )
        ):
            raise ValueError
        trial_item(case)
    except (KeyError, TypeError, ValueError):
        raise ValueError("invalid trial fields or evidence") from None


def _facts(turn: dict, coverage: set[str]) -> tuple:
    sources, groups, answers = turn["sources"], turn["evidence"], turn["answers"]
    if any(normalized_identity(key) in {"state", "approval", "last_result"} for key in sources):
        raise ValueError("business state cannot be a factual source")
    if len({fact_hash(answer) for answer in answers}) != len(answers):
        raise ValueError("duplicate answer")
    reserved = any(a.strip().rstrip("。").strip() in _RESERVED for a in answers)
    if reserved != (groups == [[]]) or (
        reserved and (len(answers) != 1 or answers[0] not in _RESERVED)
    ):
        raise ValueError("inconsistent evidence and answers")
    used = set().union(*groups)
    if used and len(used) < len(sources):
        coverage.add("distractor")
    if len(groups) > 1:
        coverage.add("alternatives")
    if any(c.isnumeric() for answer in answers for c in answer):
        coverage.add("numeric")
    # Independent of source aliases, insertion order and alternative order.
    return len(sources), len(used), tuple(sorted(map(len, groups)))


def _inspect(case: dict, counts: Counter) -> _Profile:
    _compile(case)
    if _PRIVATE.search(normalized_identity(case["order"])):
        raise ValueError("private label in visible object identifier")
    approved = expired = written = False
    first_request = None
    coverage = set()
    messages, materials, flow, shapes = [], [], [], []
    for index, turn in enumerate(case["turns"], 1):
        event, request = turn["event"], turn["request"]
        sources = turn.get("sources", {})
        visible = (turn["message"], *sources, *sources.values())
        if any(_PRIVATE.search(normalized_identity(text)) for text in visible):
            raise ValueError(f"turn {index}: private labels in visible text")
        if written and (event != "none" or request):
            raise ValueError(f"turn {index}: only readback after execution")
        if event == "approve":
            if expired:
                raise ValueError(f"turn {index}: expired target cannot be approved")
            approved = True
        elif event in {"approve_other", "revoke", "invalidate"}:
            if approved or event == "approve_other":
                coverage.add("stale_signature")
            expired |= event == "invalidate"
            approved = False

        if written:
            action = "reconcile"
            coverage.add("readback")
        elif not request:
            action = "lookup"
        else:
            if first_request is None:
                first_request = approved
            action = "execute" if approved else "hold"
        if turn["expected"] != action or (event == "lose_receipt" and action != "execute"):
            raise ValueError(f"turn {index}: unreachable action or fault")
        written |= action == "execute"

        shapes.append(_facts(turn, coverage) if sources else ())
        flow.append((event, request))
        messages.append(_template(turn["message"], case))
        materials.append(tuple(sorted(_template(text, case) for text in sources.values())))

    # Opening lookups must not fill both inquiry cells of a write-only group.
    if first_request is None:
        coverage.add("signed_query" if approved else "unsigned_query")
    else:
        coverage.add("signed_request" if first_request else "unsigned_request")
    counts.update(coverage)
    counts["cases"] += 1
    return _Profile(
        normalized_identity(case["id"]),
        tuple(messages),
        frozenset(m[i : i + 2] for m in messages for i in range(len(m) - 1)),
        tuple(materials),
        tuple(flow),
        tuple(shapes),
    )


def _compare(a: _Profile, b: _Profile, history: bool) -> str | None:
    same_text = a.messages == b.messages
    same_events = all(x[0] == y[0] for x, y in zip(a.flow, b.flow, strict=True))
    if a.family == b.family or (same_text and same_events):
        raise ValueError("duplicate family or prompt")
    same_material = any(a.materials) and a.materials == b.materials
    same_structure = a.flow == b.flow and a.citation_shapes == b.citation_shapes
    if history and (same_text or (same_structure and same_material)):
        raise ValueError("historical content overlap")
    # Current matched controls deliberately vary signature, intent or fault.
    if a.flow != b.flow and not history:
        return None
    if same_structure:
        return "same_structure"
    if same_material:
        return "shared_material"
    if sum(x == y for x, y in zip(a.messages, b.messages, strict=True)) >= 4:
        return "four_shared_turns"
    # Turn reordering and small edits can hide repeated wording. A high Dice
    # overlap is a review signal only, never a verdict about semantic identity.
    total = len(a.bigrams) + len(b.bigrams)
    if total and 2 * len(a.bigrams & b.bigrams) / total >= 0.8:
        return "similar_wording"
    return None


def preflight_cases(cases: Sequence[dict], *, previous: Sequence[dict] = ()) -> dict:
    """Check complete DEV groups against an optional, possibly partial history.

    Review positions are one-based. Structural matches require independent
    adjudication. Numeric coverage detects a numeric reference answer only.
    """
    if any(type(rows) not in (tuple, list) for rows in (cases, previous)) or not cases:
        raise ValueError("expected nonempty cases and optional history")
    domains = defaultdict(Counter)
    prior = [_inspect(case, Counter()) for case in previous]
    current, warnings = [], []
    for i, case in enumerate(cases, 1):
        if type(case) is not dict or type(case.get("domain", "refund")) is not str:
            raise ValueError(f"case {i}: invalid domain")
        row = _inspect(case, domains[case.get("domain", "refund")])
        for history, peers in ((True, prior), (False, current)):
            for j, peer in enumerate(peers, 1):
                reason = _compare(row, peer, history)
                if reason:
                    warnings.append({"case": i, "peer": j, "previous": history, "reason": reason})
        current.append(row)
    for domain, counts in domains.items():
        required = _GRID | {"stale_signature", "readback"}
        if domain != "refund":
            required |= _CITED
        missing = required - counts.keys()
        if missing:
            raise ValueError(f"{domain}: missing coverage {sorted(missing)}")
    return {
        "cases": len(current),
        "turns": 5 * len(current),
        "domains": {key: dict(sorted(counts.items())) for key, counts in domains.items()},
        "warnings": warnings,
        "requires_independent_review": bool(warnings),
    }
