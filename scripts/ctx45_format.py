"""Pinned, non-repairing wire contract for controlled context experiments."""

import json

from scripts.ctx43_score import _ACTIONS, score
from scripts.ctx45_shape import explain

from packages.model_gateway.contracts import StructuredOutputSchema


def decision_schema() -> StructuredOutputSchema:
    """Only the shape and public action vocabulary. Never embed correct refs."""
    return StructuredOutputSchema(
        name="evidence_decision",
        strict=True,
        json_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": list(_ACTIONS)},
                "value": {"type": "string"},
                "refs": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["action", "value", "refs"],
        },
    )


def schema_bytes(schema: StructuredOutputSchema) -> int:
    envelope = {
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": schema.name,
                "strict": schema.strict,
                "schema": schema.json_schema,
            },
        }
    }
    return len(json.dumps(envelope, ensure_ascii=False).encode())


def grade(proposal: str, example: dict) -> dict:
    """Diagnostic controls neither coerce the answer nor award partial credit."""
    refs = [f"e{i + 1}" for i in range(len(example["events"]))]
    gold = dict(
        action=example["action"],
        values=[example["value"]] if example["action"] == "answer" else [],
        groups=[example["refs"]],
        forbidden=[],
    )
    return dict(reason=explain(proposal), **score(gold, proposal, refs))
