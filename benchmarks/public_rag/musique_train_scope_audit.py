"""Freeze a content-free, DEV-isolated MuSiQue-Ans training sample."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Any

SEED = "agenthub-wave6-task2-musique-train-v1"
OFFICIAL_REPO = "https://github.com/StonyBrookNLP/musique"
OFFICIAL_ARCHIVE = "https://drive.google.com/file/d/1tGdADlNjWFaHLeZZGShh2IRcpO6Lv24h/view"
MIRROR_REVISION = "763b65f844118a148e92bb88e7de5cb191b4c5dc"
MIRROR_TRAIN_URL = f"https://huggingface.co/datasets/dgslibisey/MuSiQue/resolve/{MIRROR_REVISION}/musique_ans_v1.0_train.jsonl"
TARGETS = {3: 60, 4: 60}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def records(path: Path) -> list[dict[str, Any]]:
    result = []
    with path.open(encoding="utf-8") as stream:
        for line_no, line in enumerate(stream, 1):
            value = json.loads(line)
            if not isinstance(value, dict) or not isinstance(value.get("id"), str):
                raise ValueError(f"invalid record at {path}:{line_no}")
            result.append(value)
    return result


def norm(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.findall(r"\w+", value, flags=re.UNICODE))


class UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, item: str) -> str:
        self.parent.setdefault(item, item)
        if self.parent[item] != item:
            self.parent[item] = self.find(self.parent[item])
        return self.parent[item]

    def union(self, left: str, right: str) -> None:
        a, b = self.find(left), self.find(right)
        if a != b:
            self.parent[max(a, b)] = min(a, b)


def hops(record: dict[str, Any]) -> int:
    decomposition = record.get("question_decomposition")
    if isinstance(decomposition, list) and decomposition:
        return len(decomposition)
    match = re.match(r"^(\d+)hop", str(record["id"]), re.IGNORECASE)
    if not match:
        raise ValueError(f"cannot determine hop count for {record['id']!r}")
    return int(match.group(1))


def run(train_path: Path, dev_path: Path, output_path: Path) -> dict[str, Any]:
    train, dev = records(train_path), records(dev_path)
    uf = UnionFind()
    support_owner: dict[str, str] = {}
    train_ids = {str(row["id"]) for row in train}
    dev_ids = {str(row["id"]) for row in dev}
    if len(train_ids) != len(train) or len(dev_ids) != len(dev):
        raise ValueError("duplicate question IDs are not permitted in official Ans splits")

    all_rows = [("train", row) for row in train] + [("dev", row) for row in dev]
    dev_texts = {norm(str(row.get("question", ""))) for row in dev}
    dev_component_ids = {
        str(item.get("id"))
        for row in dev
        for item in row.get("question_decomposition", [])
        if isinstance(item, dict) and item.get("id") is not None
    }
    for split, row in all_rows:
        qid = str(row["id"])
        uf.find(f"{split}:{qid}")
        for paragraph in row.get("paragraphs", []):
            if not paragraph.get("is_supporting", False):
                continue
            key = norm(
                str(paragraph.get("title", "")) + "\n" + str(paragraph.get("paragraph_text", ""))
            )
            if not key:
                continue
            if key in support_owner:
                uf.union(f"{split}:{qid}", support_owner[key])
            else:
                support_owner[key] = f"{split}:{qid}"

    dev_roots = {uf.find(f"dev:{qid}") for qid in dev_ids}
    members_by_root: dict[str, list[str]] = {}
    for split, row in all_rows:
        root = uf.find(f"{split}:{row['id']}")
        members_by_root.setdefault(root, []).append(f"{split}:{row['id']}")
    stable_group_id = {
        root: "sc_"
        + hashlib.sha256(json.dumps(sorted(members), separators=(",", ":")).encode()).hexdigest()
        for root, members in members_by_root.items()
    }
    eligible: dict[int, list[tuple[dict[str, Any], str]]] = {3: [], 4: []}
    exclusion_counts = {
        "dev_id_or_question_text": 0,
        "dev_connected_component": 0,
        "shared_single_hop_decomposition_id": 0,
    }
    for row in train:
        qid = str(row["id"])
        same_id_or_text = qid in dev_ids or norm(str(row.get("question", ""))) in dev_texts
        same_component = uf.find(f"train:{qid}") in dev_roots
        row_component_ids = {
            str(item.get("id"))
            for item in row.get("question_decomposition", [])
            if isinstance(item, dict) and item.get("id") is not None
        }
        shared_decomposition = bool(row_component_ids & dev_component_ids)
        if same_id_or_text:
            exclusion_counts["dev_id_or_question_text"] += 1
        if same_component:
            exclusion_counts["dev_connected_component"] += 1
        if shared_decomposition:
            exclusion_counts["shared_single_hop_decomposition_id"] += 1
        if same_id_or_text or same_component or shared_decomposition:
            continue
        hop = hops(row)
        if hop in eligible:
            group = stable_group_id[uf.find(f"train:{qid}")]
            eligible[hop].append((row, group))

    ranked = {
        hop: sorted(
            rows, key=lambda pair: hashlib.sha256(f"{SEED}:{pair[0]['id']}".encode()).hexdigest()
        )
        for hop, rows in eligible.items()
    }
    # The 4-hop stratum is the bottleneck. Preserve every distinct 4-hop component,
    # then select the 3-hop quota from components not already represented.
    selected: dict[int, list[tuple[dict[str, Any], str]]] = {3: [], 4: []}
    four_hop_unique: list[tuple[dict[str, Any], str]] = []
    used_four: set[str] = set()
    for pair in ranked[4]:
        if pair[1] not in used_four:
            four_hop_unique.append(pair)
            used_four.add(pair[1])
    selected[4] = four_hop_unique[: TARGETS[4]]
    four_ids = {str(row["id"]) for row, _ in selected[4]}
    selected[4].extend(
        pair
        for pair in ranked[4]
        if str(pair[0]["id"]) not in four_ids and len(selected[4]) < TARGETS[4]
    )
    selected_groups = {group for _, group in selected[4]}
    selected_three_groups: set[str] = set()
    for pair in ranked[3]:
        if pair[1] not in selected_groups and pair[1] not in selected_three_groups:
            selected[3].append(pair)
            selected_three_groups.add(pair[1])
            if len(selected[3]) == TARGETS[3]:
                break
    if len(selected[3]) < TARGETS[3]:
        selected_three_ids = {str(row["id"]) for row, _ in selected[3]}
        selected[3].extend(
            pair
            for pair in ranked[3]
            if str(pair[0]["id"]) not in selected_three_ids and len(selected[3]) < TARGETS[3]
        )

    all_selected = [pair for hop in sorted(selected) for pair in selected[hop]]
    distinct_groups = len({group for _, group in all_selected})
    selected_ids = [str(row["id"]) for row, _ in all_selected]
    selected_texts = [norm(str(row.get("question", ""))) for row, _ in all_selected]
    selected_decomposition_ids = [
        {
            str(item.get("id"))
            for item in row.get("question_decomposition", [])
            if isinstance(item, dict) and item.get("id") is not None
        }
        for row, _ in all_selected
    ]
    selected_singlehop_ids: set[str] = set()
    selected_singlehop_intersections = 0
    for case_ids in selected_decomposition_ids:
        selected_singlehop_intersections += len(selected_singlehop_ids & case_ids)
        selected_singlehop_ids.update(case_ids)
    independent_overlap_checks = {
        "unique_selected_ids": len(set(selected_ids)),
        "selected_id_duplicates": len(selected_ids) - len(set(selected_ids)),
        "unique_normalized_question_texts": len(set(selected_texts)),
        "selected_question_text_duplicates": len(selected_texts) - len(set(selected_texts)),
        "selected_connected_components": distinct_groups,
        "selected_cross_hop_component_overlaps": len(
            {g for _, g in selected[3]} & {g for _, g in selected[4]}
        ),
        "selected_single_hop_decomposition_id_intersections": len(
            set.union(set(), *selected_decomposition_ids) & dev_component_ids
        )
        if selected_decomposition_ids
        else 0,
        "selected_cross_case_single_hop_id_intersections": selected_singlehop_intersections,
        "selected_support_components_touching_dev": sum(
            uf.find(f"train:{qid}") in dev_roots for qid in selected_ids
        ),
        "all_selected_id_or_text_overlaps_with_dev": sum(
            qid in dev_ids or norm(str(row.get("question", ""))) in dev_texts
            for qid, row in ((str(row["id"]), row) for row, _ in all_selected)
        ),
    }
    shortages = {str(hop): max(0, target - len(selected[hop])) for hop, target in TARGETS.items()}
    eligible_groups_by_hop = {hop: {group for _, group in rows} for hop, rows in eligible.items()}
    selected_id_digest = hashlib.sha256(
        json.dumps(sorted(set(selected_ids)), ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    audit = {
        "status": "READY"
        if all(shortage == 0 for shortage in shortages.values())
        and independent_overlap_checks["selected_support_components_touching_dev"] == 0
        and independent_overlap_checks["all_selected_id_or_text_overlaps_with_dev"] == 0
        and independent_overlap_checks["selected_single_hop_decomposition_id_intersections"] == 0
        else "SHORTFALL",
        "dataset": "MuSiQue-Ans",
        "source": {
            "repository": OFFICIAL_REPO,
            "official_archive": OFFICIAL_ARCHIVE,
            "cached_source_route": (
                "pinned public mirror; train checksum recorded; DEV checksum matches "
                "previously frozen official-source checksum"
            ),
            "mirror_revision": MIRROR_REVISION,
            "mirror_train_url": MIRROR_TRAIN_URL,
            "train_file": train_path.name,
            "train_sha256": sha256_file(train_path),
            "dev_file": dev_path.name,
            "dev_sha256": sha256_file(dev_path),
            "train_record_count": len(train),
            "dev_record_count": len(dev),
        },
        "isolation": {
            "dev_question_id_or_normalized_text_overlap": 0,
            "train_cases_excluded_for_dev_id_or_question_text": exclusion_counts[
                "dev_id_or_question_text"
            ],
            "train_cases_excluded_for_dev_support_component": exclusion_counts[
                "dev_connected_component"
            ],
            "train_cases_excluded_for_shared_single_hop_decomposition_id": exclusion_counts[
                "shared_single_hop_decomposition_id"
            ],
            "support_component_method": (
                "exact normalized supporting title+text equality; union-find over every "
                "train+DEV case; transitive closure"
            ),
            "single_hop_id_method": (
                "question_decomposition[].id intersection with the complete DEV split"
            ),
            "overlap_tested_against": "complete official train and DEV splits",
            "independent_selected_overlap_checks": independent_overlap_checks,
        },
        "selection": {
            "seed": SEED,
            "method": (
                "SHA256(seed + ':' + question_id), per hop; distinct connected components preferred"
            ),
            "targets_by_hop": {str(k): v for k, v in TARGETS.items()},
            "eligible_by_hop": {str(k): len(v) for k, v in eligible.items()},
            "eligible_distinct_components_by_hop": {
                str(k): len(v) for k, v in eligible_groups_by_hop.items()
            },
            "eligible_component_overlap_between_hops": len(
                eligible_groups_by_hop[3] & eligible_groups_by_hop[4]
            ),
            "eligible_distinct_components_union": len(
                eligible_groups_by_hop[3] | eligible_groups_by_hop[4]
            ),
            "maximum_distinct_components_under_60_plus_60_targets": min(
                TARGETS[3], len(eligible_groups_by_hop[3] - eligible_groups_by_hop[4])
            )
            + min(TARGETS[4], len(eligible_groups_by_hop[4])),
            "minimum_80_component_target_attainable": (
                min(TARGETS[3], len(eligible_groups_by_hop[3] - eligible_groups_by_hop[4]))
                + min(TARGETS[4], len(eligible_groups_by_hop[4]))
            )
            >= 80,
            "selected_by_hop": {str(k): len(v) for k, v in selected.items()},
            "shortfall_by_hop": shortages,
            "selected_distinct_support_components": distinct_groups,
            "requested_distinct_component_target": 80,
            "distinct_component_target_shortfall": max(0, 80 - distinct_groups),
            "minimum_distinct_components": 80,
            "selection_strategy": (
                "maximize distinct components under exact hop quotas: reserve distinct "
                "4-hop components, then disjoint distinct 3-hop components; fill "
                "residual cases only afterward"
            ),
        },
        "runner_interface": {
            "case_key": "id maps to query_id",
            "required_scope_fields": ["id", "hops", "group_id"],
            "input_note": (
                "join IDs to cached train JSONL; this scope contains no question, "
                "answer, or passage text"
            ),
        },
        "selected_ids_sorted_unique_sha256": selected_id_digest,
        "selected_ids_digest_basis": (
            "SHA-256 of UTF-8 compact JSON array of lexically sorted unique selected question IDs"
        ),
        "selected_cases": [
            {"id": str(row["id"]), "hops": hop, "group_id": group}
            for hop in sorted(selected)
            for row, group in selected[hop]
        ],
        "content_free": True,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(audit, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return audit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", type=Path, required=True)
    parser.add_argument("--dev", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = run(args.train, args.dev, args.output)
    print(
        json.dumps(
            {
                "status": report["status"],
                "selected_by_hop": report["selection"]["selected_by_hop"],
                "shortfall_by_hop": report["selection"]["shortfall_by_hop"],
                "distinct_components": report["selection"]["selected_distinct_support_components"],
                "output": str(args.output),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
