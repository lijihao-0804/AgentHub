"""Offline matched preferences from Yang et al., JudgmentBench (2026).

Upstream https://huggingface.co/datasets/judgmentbench/JudgmentBench
Use only the comparative judgment counts. No task documents, generated
answers, human profiles or model calls are needed. No source data bundled.
"""

import csv
import hashlib
import io
import json
import sys
from pathlib import Path

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.calibration.preferences import Preference, audit_preferences

REVISION = "e4ae23e37c50065d4740b35bf7643616b709e436"
# Keep the reference first; the other judges have equal voting weights.
FILES = {
    "human": "9dd45a24911e233299cb8de6984d565ff6f71ee6e08fa44fd370d4fb2b57e392",
    "gpt_5_4": "d16c022f58ea5670af889cfb9b78ff51ba3025c2a55f76617432f22da18d4049",
    "gpt_5_4_mini": "cbb11150b34f097f7087b9059ff3076fe32219e2493f613845fc69eaa1720153",
    "qwen_3_7_max": "18052c93656356f684a471c1b4bc26c6c34c1c570ebc0908114bdb3bbd31d73e",
    "gemini_3_1_pro": "20035a61aaa55e0ebec35d138bbb4aeb7796ed6a56be9c4945608fe059beb559",
    "claude_opus_4_8": "83c983141daf0a36857786e8b457a8fc804e4bd7cef6c15f61bb9d6829f6fc51",
    "claude_sonnet_5": "3425e6c7b0cecba238687a7508280bc32d0d95cf56ea87aafa76f26e11b16cba",
    "gemini_3_6_flash": "59250c80cd6fe622acd129a97a91e210c25ea98885d0ce377d9b72d483f5d730",
    "glm_5_2": "5a904312d15fca3c0e882f66f2a05b799619393ff54b716ec137c014cfe5cc6b",
}
_NAME = "annotations_comparative_judgment.csv"


def _decode(raw: bytes, *, human: bool) -> dict[tuple[str, ...], str]:
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
    header = reader.fieldnames
    role = "annotator_id" if human else "corresponding_annotator_id"
    keys = (
        "task_id",
        role,
        "annotation_order",
        "task_slot_order",
        "method_step_order",
        "option_a_output_id",
        "option_b_output_id",
    )
    required = {*keys, "preferred_option", "preferred_output_id", "annotation_id"}
    if not header or len(header) != len(set(header)) or not required.issubset(header):
        raise ValueError("Unexpected assignment columns")
    annotations, rows = set(), {}
    for row in reader:
        if None in row or not all(row[k] and row[k] == row[k].strip() for k in required):
            raise ValueError("Missing assignment field")
        key = tuple(row[k] for k in keys)
        selected = row["preferred_option"]
        if (
            key in rows
            or row["annotation_id"] in annotations
            or key[-2] == key[-1]
            or selected not in ("A", "B")
            or row["preferred_output_id"] != key[-2 if selected == "A" else -1]
        ):
            raise ValueError("Invalid or repeated assignment")
        annotations.add(row["annotation_id"])
        rows[key] = selected
    return rows


def load_pairs(root: Path) -> list[Preference]:
    """Use upstream directory layout. Join by assignment and both oriented outputs."""
    sources = []
    for source, digest in FILES.items():
        folder = root / source if source == "human" else root / "autograders" / source
        with (folder / _NAME).open("rb") as f:
            raw = f.read(16_000_001)
        if len(raw) > 16_000_000 or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("Comparative judgment file differs from pinned release")
        sources.append(_decode(raw, human=source == "human"))
    human, *judges = sources
    if not human or any(model.keys() != human.keys() for model in judges):
        raise ValueError("Unmatched or missing model assignment")
    return [
        Preference(
            assignment=canonical_json_hash(["e7-assignment", *key]),
            task=canonical_json_hash(["e7-task", key[0]]),
            reviewer=canonical_json_hash(["e7-reviewer", key[1]]),
            human=choice,
            judges=tuple(model[key] for model in judges),
        )
        for key, choice in human.items()
    ]


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m scripts.eval4_judgmentbench <pinned-directory>")
    print(json.dumps(audit_preferences(load_pairs(Path(sys.argv[1]))), sort_keys=True))
