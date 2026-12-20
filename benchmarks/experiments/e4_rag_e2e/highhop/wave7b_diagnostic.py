"""Create the offline Wave 7B structural diagnostic from historical receipts."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from .wave7b_cot import parse_cot_response

ROOT = Path(__file__).resolve().parents[4]
DEFAULT_INPUT = ROOT / ".scratch/wave6-20261218/highhop/paid-run/raw_outputs.jsonl"
DEFAULT_OUTPUT = ROOT / "docs/reviews/evidence/exp-e48/wave7b_cot_diagnostic.json"


def build_diagnostic(source: Path) -> dict[str, Any]:
    lines = [line for line in source.read_text(encoding="utf-8").splitlines() if line.strip()]
    all_rows = [json.loads(line) for line in lines]
    rows = [row for row in all_rows if row.get("variant") == "R6b_cot"]
    if len(rows) != 120:
        raise ValueError(f"expected exactly 120 R6b_cot rows, found {len(rows)}")
    parsed = [
        parse_cot_response(row.get("provider_content"), finish_reason=row.get("finish_reason"))
        for row in rows
    ]
    formats = Counter(item["format"] for item in parsed)
    finishes = Counter(row.get("finish_reason") for row in rows)
    variants = Counter(row.get("variant") for row in all_rows)
    return {
        "experiment": "exp-e48",
        "wave": "7B",
        "mode": "offline_only",
        "source": str(source.relative_to(ROOT)),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "source_row_count": len(all_rows),
        "row_count": len(rows),
        "expected_row_count": 120,
        "derived_variant": "R6b_cot",
        "finish_reasons": dict(sorted(finishes.items(), key=lambda item: str(item[0]))),
        "formats": dict(sorted(formats.items())),
        "variants": dict(sorted(variants.items())),
        "valid_strict_cot_contract": sum(item["valid"] for item in parsed),
        "malformed_or_contract_invalid": sum(not item["valid"] for item in parsed),
        "truncated": sum(item["truncated"] for item in parsed),
        "served_models": sorted({row.get("served_model") for row in rows}),
        "raw_content_included": False,
        "private_reasoning_included": False,
        "paid_runs_performed": 0,
        "notes": [
            "Counts and hashes only; provider and reasoning content are excluded.",
            "Historical rows are audited with the Wave 7B strict contract for comparison. "
            "No receipts are changed.",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    diagnostic = build_diagnostic(args.input)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(diagnostic, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
