"""Build an offline Wave7B/7C scope against complete official MuSiQue splits."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# ruff: noqa: E402 -- direct script execution needs ROOT on sys.path first.
from benchmarks.public_rag import musique_train_scope_audit as audit

TRAIN = ROOT / ".scratch" / "musique-official-20261218" / "musique_ans_v1.0_train.jsonl"
DEV = ROOT / ".scratch" / "musique-official-20261218" / "musique_ans_v1.0_dev.jsonl"
PRIOR_SCOPE = ROOT / "docs" / "reviews" / "evidence" / "exp-e48" / "musique-train-scope.json"
OUTPUT = ROOT / ".scratch" / "wave7-20261220" / "wave7-scope.json"
SEED = 20261220
TARGETS = {"7B": {3: 30, 4: 30}, "7C": {2: 40, 3: 40, 4: 40}}
BIS_TARGET = 60
SEVEN_C_BIS_SCOPE = ROOT / "docs" / "reviews" / "evidence" / "exp-e49" / "tier3_scope.json"


def _subquestion_ids(row: dict[str, Any]) -> set[str]:
    return {
        str(item["id"])
        for item in row.get("question_decomposition", [])
        if isinstance(item, dict) and item.get("id") is not None
    }


def _load_prior(
    path: Path, records_by_id: dict[str, dict[str, Any]]
) -> tuple[set[str], dict[str, Any]]:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    cases = manifest.get("selected_cases")
    if not isinstance(cases, list) or (path == PRIOR_SCOPE and len(cases) != 120):
        raise ValueError("committed E4.8 scope must contain exactly 120 selected_cases")
    ids: set[str] = set()
    for case in cases:
        query_id = case.get("id") if isinstance(case, dict) else None
        if not isinstance(query_id, str) or query_id not in records_by_id or query_id in ids:
            raise ValueError(f"invalid or duplicate prior selected case: {query_id!r}")
        if case.get("hops") != audit.hops(records_by_id[query_id]):
            raise ValueError(f"prior manifest hop mismatch for {query_id}")
        ids.add(query_id)
    return ids, manifest


def _group_records(
    train: list[dict[str, Any]], dev: list[dict[str, Any]]
) -> tuple[audit.UnionFind, dict[str, str]]:
    uf = audit.UnionFind()
    support_owner: dict[str, str] = {}
    members: dict[str, list[str]] = {}
    for split, rows in (("train", train), ("dev", dev)):
        for row in rows:
            key = f"{split}:{row['id']}"
            uf.find(key)
            for paragraph in row.get("paragraphs", []):
                if paragraph.get("is_supporting", False):
                    normalized = audit.norm(
                        str(paragraph.get("title", ""))
                        + "\n"
                        + str(paragraph.get("paragraph_text", ""))
                    )
                    if normalized:
                        if normalized in support_owner:
                            uf.union(key, support_owner[normalized])
                        else:
                            support_owner[normalized] = key
    for split, rows in (("train", train), ("dev", dev)):
        for row in rows:
            members.setdefault(uf.find(f"{split}:{row['id']}"), []).append(f"{split}:{row['id']}")
    stable = {
        root: "sc_"
        + hashlib.sha256(json.dumps(sorted(values), separators=(",", ":")).encode()).hexdigest()
        for root, values in members.items()
    }
    return uf, {
        f"{split}:{row['id']}": stable[uf.find(f"{split}:{row['id']}")]
        for split, rows in (("train", train), ("dev", dev))
        for row in rows
    }


def build_scope(
    train_path: Path = TRAIN, dev_path: Path = DEV, prior_path: Path = PRIOR_SCOPE
) -> dict[str, Any]:
    train, dev = audit.records(train_path), audit.records(dev_path)
    train_by_id = {str(row["id"]): row for row in train}
    if len(train_by_id) != len(train):
        raise ValueError("duplicate train IDs")
    prior_ids, prior_manifest = _load_prior(prior_path, train_by_id)
    uf, group_by_key = _group_records(train, dev)
    dev_ids = {str(row["id"]) for row in dev}
    dev_text = {audit.norm(str(row.get("question", ""))) for row in dev}
    dev_decomp = set().union(*(_subquestion_ids(row) for row in dev))
    dev_roots = {uf.find(f"dev:{query_id}") for query_id in dev_ids}
    prior_roots = {uf.find(f"train:{query_id}") for query_id in prior_ids}
    prior_decomp = set().union(*(_subquestion_ids(train_by_id[q]) for q in prior_ids))
    eligible: dict[int, list[dict[str, Any]]] = {2: [], 3: [], 4: []}
    excluded = {
        "dev_id_or_normalized_question": 0,
        "dev_transitive_support_component": 0,
        "dev_shared_decomposition_id": 0,
        "prior_id_or_normalized_question": 0,
        "prior_transitive_support_component": 0,
        "prior_shared_decomposition_id": 0,
    }
    for row in train:
        qid = str(row["id"])
        text = audit.norm(str(row.get("question", "")))
        root = uf.find(f"train:{qid}")
        decomp = _subquestion_ids(row)
        checks = {
            "dev_id_or_normalized_question": qid in dev_ids or text in dev_text,
            "dev_transitive_support_component": root in dev_roots,
            "dev_shared_decomposition_id": bool(decomp & dev_decomp),
            "prior_id_or_normalized_question": qid in prior_ids
            or text in {audit.norm(str(train_by_id[p].get("question", ""))) for p in prior_ids},
            "prior_transitive_support_component": root in prior_roots,
            "prior_shared_decomposition_id": bool(decomp & prior_decomp),
        }
        for label, matched in checks.items():
            excluded[label] += int(matched)
        if any(checks.values()):
            continue
        hop = audit.hops(row)
        if hop in eligible:
            eligible[hop].append(row)
    groups: dict[str, str] = {str(row["id"]): group_by_key[f"train:{row['id']}"] for row in train}
    blocked_ids: set[str] = set()
    blocked_groups: set[str] = set()
    blocked_decomp: set[str] = set()
    cohorts = {}
    for index, (name, targets) in enumerate(TARGETS.items()):
        by_hop: dict[str, list[str]] = {}
        shortfall: dict[str, int] = {}
        for hop, target in targets.items():
            pool = [
                row
                for row in eligible[hop]
                if str(row["id"]) not in blocked_ids
                and groups[str(row["id"])] not in blocked_groups
                and not (_subquestion_ids(row) & blocked_decomp)
            ]
            pool.sort(
                key=lambda row: hashlib.sha256(f"{SEED + index}:{row['id']}".encode()).hexdigest()
            )
            chosen = pool[:target]
            ids = [str(row["id"]) for row in chosen]
            by_hop[str(hop)] = ids
            shortfall[str(hop)] = target - len(ids)
            blocked_ids.update(ids)
            blocked_groups.update(groups[q] for q in ids)
            for row in chosen:
                blocked_decomp.update(_subquestion_ids(row))
        flat = [q for ids in by_hop.values() for q in ids]
        cohorts[name] = {
            "query_ids_by_hop": by_hop,
            "query_ids": flat,
            "query_ids_sha256": hashlib.sha256(
                json.dumps(flat, separators=(",", ":")).encode()
            ).hexdigest(),
            "shortfall_by_hop": shortfall,
        }
    all_selected = {q for cohort in cohorts.values() for q in cohort["query_ids"]}
    selected_groups = {groups[q] for q in all_selected}
    selected_decomp = (
        set().union(*(_subquestion_ids(train_by_id[q]) for q in all_selected))
        if all_selected
        else set()
    )
    audit_result = {
        "prior_selected_case_count": len(prior_ids),
        "dev_record_count": len(dev),
        "exclusion_counts": excluded,
        "eligible_by_hop": {str(hop): len(rows) for hop, rows in eligible.items()},
        "eligible_distinct_groups_by_hop": {
            str(hop): len({groups[str(row["id"])] for row in rows})
            for hop, rows in eligible.items()
        },
        "wave_cohort_query_overlap": sum(
            len(set(cohorts[a]["query_ids"]) & set(cohorts[b]["query_ids"]))
            for a, b in (("7B", "7C"),)
        ),
        "selected_dev_group_overlap": len(
            selected_groups & {group_by_key[f"dev:{q}"] for q in dev_ids}
        ),
        "selected_prior_group_overlap": len(selected_groups & {groups[q] for q in prior_ids}),
        "selected_dev_decomposition_overlap": len(selected_decomp & dev_decomp),
        "selected_prior_decomposition_overlap": len(selected_decomp & prior_decomp),
        "all_eligible_4hop_groups_exhausted": len({groups[str(row["id"])] for row in eligible[4]})
        == 0,
    }
    if any(
        audit_result[key]
        for key in (
            "wave_cohort_query_overlap",
            "selected_dev_group_overlap",
            "selected_prior_group_overlap",
            "selected_dev_decomposition_overlap",
            "selected_prior_decomposition_overlap",
        )
    ):
        raise ValueError(f"strict isolation failed: {audit_result}")
    return {
        "protocol": "wave7-strict-official-dev-train-isolation-v1",
        "status": "FROZEN_OFFLINE_NO_PROVIDER_DISPATCH",
        "source": {
            "train_sha256": audit.sha256_file(train_path),
            "dev_sha256": audit.sha256_file(dev_path),
            "train_count": len(train),
            "dev_count": len(dev),
        },
        "prior_manifest": {
            "path": str(prior_path),
            "sha256": audit.sha256_file(prior_path),
            "selected_case_count": len(prior_ids),
            "selected_ids_sha256": hashlib.sha256(
                json.dumps(sorted(prior_ids), separators=(",", ":")).encode()
            ).hexdigest(),
        },
        "cohorts": cohorts,
        "isolation_audit": audit_result,
    }


def build_7b_bis_scope(
    train_path: Path = TRAIN,
    dev_path: Path = DEV,
    prior_path: Path = PRIOR_SCOPE,
    seven_c_path: Path = SEVEN_C_BIS_SCOPE,
) -> dict[str, Any]:
    """Build the 60-case 3-hop bis scope with strict graph isolation.

    This reuses the official train/DEV support graph and excludes both the
    historical E4.8 cases and every case in the frozen 7C-bis manifest.
    """
    train, dev = audit.records(train_path), audit.records(dev_path)
    by_id = {str(row["id"]): row for row in train}
    prior_ids, prior_manifest = _load_prior(prior_path, by_id)
    seven_c = json.loads(seven_c_path.read_text(encoding="utf-8"))
    if "cohort" in seven_c:
        seven_c_ids = {
            str(qid)
            for qids in seven_c["cohort"].get("query_ids_by_hop", {}).values()
            for qid in qids
        }
    else:
        seven_c_ids = {
            str(qid)
            for cohort in seven_c.get("cohorts", {}).values()
            for qid in cohort.get("query_ids", [])
        }
    if not seven_c_ids or not seven_c_ids <= set(by_id):
        raise ValueError("7C-bis manifest must contain train IDs only")
    uf, groups = _group_records(train, dev)
    dev_ids = {str(row["id"]) for row in dev}
    dev_text = {audit.norm(str(row.get("question", ""))) for row in dev}
    dev_decomp = set().union(*(_subquestion_ids(row) for row in dev))
    prior_text = {audit.norm(str(by_id[q].get("question", ""))) for q in prior_ids}
    prior_roots = {uf.find(f"train:{q}") for q in prior_ids}
    prior_decomp = set().union(*(_subquestion_ids(by_id[q]) for q in prior_ids))
    seven_c_roots = {uf.find(f"train:{q}") for q in seven_c_ids}
    seven_c_decomp = set().union(*(_subquestion_ids(by_id[q]) for q in seven_c_ids))
    excluded = {
        name: 0
        for name in (
            "dev_id_or_normalized_question",
            "dev_support_component",
            "dev_decomposition_id",
            "historical_id_or_normalized_question",
            "historical_support_component",
            "historical_decomposition_id",
            "7c_bis_id_or_normalized_question",
            "7c_bis_support_component",
            "7c_bis_decomposition_id",
        )
    }
    eligible = []
    seven_c_text = {audit.norm(str(by_id[q].get("question", ""))) for q in seven_c_ids}
    for row in train:
        qid = str(row["id"])
        text = audit.norm(str(row.get("question", "")))
        decomp = _subquestion_ids(row)
        checks = {
            "dev_id_or_normalized_question": qid in dev_ids or text in dev_text,
            "dev_support_component": uf.find(f"train:{qid}")
            in {uf.find(f"dev:{q}") for q in dev_ids},
            "dev_decomposition_id": bool(decomp & dev_decomp),
            "historical_id_or_normalized_question": qid in prior_ids or text in prior_text,
            "historical_support_component": uf.find(f"train:{qid}") in prior_roots,
            "historical_decomposition_id": bool(decomp & prior_decomp),
            "7c_bis_id_or_normalized_question": qid in seven_c_ids or text in seven_c_text,
            "7c_bis_support_component": uf.find(f"train:{qid}") in seven_c_roots,
            "7c_bis_decomposition_id": bool(decomp & seven_c_decomp),
        }
        for name, matched in checks.items():
            excluded[name] += int(matched)
        if not any(checks.values()) and audit.hops(row) == 3:
            eligible.append(row)
    eligible.sort(
        key=lambda row: hashlib.sha256(f"wave7.5-7B-bis:{row['id']}".encode()).hexdigest()
    )
    chosen = eligible[:BIS_TARGET]
    if len(chosen) != BIS_TARGET:
        raise ValueError(f"7B-bis 3-hop shortfall: {len(chosen)}/{BIS_TARGET}")
    selected_ids = [str(row["id"]) for row in chosen]
    selected_groups = {groups[f"train:{q}"] for q in selected_ids}
    selected_decomp = set().union(*(_subquestion_ids(by_id[q]) for q in selected_ids))
    audit_result = {
        "candidate_3hop_count": len(eligible),
        "selected_count": len(selected_ids),
        "selected_dev_group_overlap": len(selected_groups & {uf.find(f"dev:{q}") for q in dev_ids}),
        "selected_historical_group_overlap": len(selected_groups & prior_roots),
        "selected_7c_bis_group_overlap": len(selected_groups & seven_c_roots),
        "selected_dev_decomposition_overlap": len(selected_decomp & dev_decomp),
        "selected_historical_decomposition_overlap": len(selected_decomp & prior_decomp),
        "selected_7c_bis_decomposition_overlap": len(selected_decomp & seven_c_decomp),
        "selected_query_overlap": len(set(selected_ids) & (prior_ids | seven_c_ids)),
        "exclusion_counts": excluded,
    }
    if any(value for key, value in audit_result.items() if key.endswith("overlap")):
        raise ValueError(f"strict 7B-bis isolation failed: {audit_result}")
    digest = hashlib.sha256(
        json.dumps(sorted(selected_ids), separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "protocol": "wave7.5-7B-bis-strict-official-dev-train-isolation-v1",
        "status": "FROZEN_OFFLINE_NO_PROVIDER_DISPATCH",
        "content_free": True,
        "source": {
            "train_sha256": audit.sha256_file(train_path),
            "dev_sha256": audit.sha256_file(dev_path),
            "train_count": len(train),
            "dev_count": len(dev),
        },
        "historical_scope_sha256": audit.sha256_file(prior_path),
        "seven_c_bis_scope_sha256": audit.sha256_file(seven_c_path),
        "selected_ids_sorted_unique_sha256": digest,
        "selected_cases": [
            {"id": q, "hops": 3, "group_id": groups[f"train:{q}"]} for q in selected_ids
        ],
        "isolation_audit": audit_result,
        "runner_interface": {
            "case_key": "id maps to query_id",
            "required_scope_fields": ["id", "hops", "group_id"],
            "input_note": "content-free IDs only",
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--train", type=Path, default=TRAIN)
    parser.add_argument("--dev", type=Path, default=DEV)
    parser.add_argument("--prior-scope", type=Path, default=PRIOR_SCOPE)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--bis-7b", action="store_true")
    parser.add_argument("--seven-c-bis-scope", type=Path, default=SEVEN_C_BIS_SCOPE)
    args = parser.parse_args()
    result = (
        build_7b_bis_scope(args.train, args.dev, args.prior_scope, args.seven_c_bis_scope)
        if args.bis_7b
        else build_scope(args.train, args.dev, args.prior_scope)
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["isolation_audit"], indent=2))


if __name__ == "__main__":
    main()
