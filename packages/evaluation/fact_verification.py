"""Fact verification inputs and the frozen v2 label vocabulary."""

import json
from collections.abc import Mapping


def fact_inputs(data: Mapping[str, object]) -> tuple[str, tuple[str, ...]]:
    """Only textual passages are evidence. Never stringify annotated records."""
    claim = data.get("claim")
    if not isinstance(claim, str) or not claim.strip():
        raise ValueError("BENCHMARK_SCHEMA_UNSUPPORTED:claim")
    evidence = data.get("evidence")
    if evidence is None:
        return claim, ()
    if isinstance(evidence, str):
        evidence = (evidence,)
    if not isinstance(evidence, (list, tuple)) or any(
        not isinstance(text, str) or not text.strip() for text in evidence
    ):
        raise ValueError("BENCHMARK_SCHEMA_UNSUPPORTED:evidence")
    return claim, tuple(evidence)


def fact_input_text(data: Mapping[str, object]) -> str:
    claim, evidence = fact_inputs(data)
    if not evidence:
        return claim
    return json.dumps(
        {"claim": claim, "evidence": evidence}, ensure_ascii=False, separators=(",", ":")
    )


def fact_label_v2(value: object) -> str | None:
    """Match complete tokens only. Unknown labels cannot establish agreement."""
    if not isinstance(value, str):
        return None
    token = value.strip().upper()
    if token in {"SUPPORT", "SUPPORTS", "SUPPORTED"}:
        return "SUPPORTED"
    if token in {"REFUTE", "REFUTES", "REFUTED", "CONTRADICT", "CONTRADICTS", "CONTRADICTED"}:
        return "REFUTED"
    if token in {"NOT_ENOUGH_INFO", "NOT ENOUGH INFO", "NEI", "NOINFO"}:
        return "NOT_ENOUGH_INFO"
    return None
