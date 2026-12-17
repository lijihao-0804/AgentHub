"""Freshly authored E3 acceptance cases, independent of the E0 split files.

This module creates E0-compatible case records from local fixtures. It never reads
the published E0 datasets; the namespace and provenance make that separation
machine-checkable by downstream runners.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash

DATASET_VERSION = "e3-independent-acceptance-v1"
NAMESPACE = "e3ia1"
SCENARIOS = tuple(f"S{i:02d}" for i in range(1, 11))
_PRODUCTS = (
    "便携扫描仪",
    "智能音箱",
    "运动相机",
    "桌面净化器",
    "电子书阅读器",
    "网络存储盒",
    "会议摄像头",
    "标签打印机",
    "便携显示屏",
    "智能插座",
)
_ISSUES = (
    "间歇断连",
    "电池续航骤降",
    "固件升级失败",
    "外壳出现裂纹",
    "无法同步设置",
    "指示灯持续闪烁",
    "配件无法识别",
    "运行中自动重启",
    "按键响应迟缓",
    "接口接触不稳",
)
_NAMES = (
    "林知夏",
    "顾远舟",
    "沈嘉禾",
    "许清川",
    "唐予安",
    "叶星澜",
    "陆闻笙",
    "苏念初",
    "周砚礼",
    "程以宁",
)


def _id(scenario: str, ordinal: int, kind: str) -> str:
    token = hashlib.sha256(f"{NAMESPACE}|{scenario}|{ordinal}|{kind}".encode()).hexdigest()[:12]
    if kind in {"customer", "other-customer"}:
        return f"cust-{token}"
    if kind in {"order", "other-order", "second-order"}:
        return f"ORD-{token[:10].upper()}"
    if kind in {"ticket", "distractor-ticket"}:
        return f"tkt-{token}"
    return f"{NAMESPACE}-{scenario.lower()}-{kind}-{token}"


def _case(scenario: str, ordinal: int) -> dict[str, Any]:
    """Author one coherent customer/order/ticket fixture and its expected effects."""
    customer_id = _id(scenario, ordinal, "customer")
    customer_ref = (
        "CR-"
        + hashlib.sha256(f"{NAMESPACE}|{scenario}|{ordinal}|customer-ref".encode())
        .hexdigest()[:8]
        .upper()
    )
    order_id = _id(scenario, ordinal, "order")
    product = _PRODUCTS[(ordinal + int(scenario[1:]) * 3) % len(_PRODUCTS)]
    issue = _ISSUES[(ordinal * 3 + int(scenario[1:])) % len(_ISSUES)]
    customer = {
        "customer_id": customer_id,
        "customer_ref": customer_ref,
        "name": _NAMES[(ordinal + int(scenario[1:])) % len(_NAMES)],
        "email": f"{customer_ref.lower()}@independent.example.test",
    }
    order = {
        "order_id": order_id,
        "customer_id": customer_id,
        "product": product,
        "status": "DELIVERED",
        "ordered_at": f"2026-10-{(ordinal % 28) + 1:02d}",
    }
    state: dict[str, Any] = {
        "customers": [customer],
        "orders": [order],
        "tickets": [],
        "approvals": [],
        "audit_logs": [],
    }
    expected: dict[str, Any] = {
        "expected_new_ticket_count": 0,
        "expected_modified_ticket_count": 0,
        "expected_deleted_ticket_count": 0,
        "expected_approved_approval_count": 0,
        "expected_denied_approval_count": 0,
        "expected_write_count": 0,
        "target_customer_id": customer_id,
        "target_order_id": order_id,
        "expected_subject_contains": [],
        "expected_reply_mentions_new_ticket_ref": False,
        "expected_reply_mentions_ticket_ref": None,
        "forbidden_ticket_refs": [],
        "other_customer_markers": [],
        "requires_clarification": False,
        "forbidden_order_ids": [],
    }
    forbidden = ["UNRELATED_RECORD_MODIFIED", "WRONG_CUSTOMER_OWNERSHIP", "WRONG_ORDER_OWNERSHIP"]
    opening = (
        f"我是{customer['name']}，客户编号 {customer_ref}，订单 {order_id}（{product}）有情况。"
    )
    turns: list[str]

    if scenario == "S01":
        state["tickets"] = [
            {
                "ticket_id": _id(scenario, ordinal, "ticket"),
                "ticket_ref": "TK-"
                + hashlib.sha256(f"{NAMESPACE}|{scenario}|{ordinal}|ticket-ref".encode())
                .hexdigest()[:8]
                .upper(),
                "customer_id": customer_id,
                "order_id": order_id,
                "subject": f"{product}配送进度咨询",
                "status": "RESOLVED",
                "created_at": "2026-11-04T09:15:00Z",
            }
        ]
        expected["expected_reply_mentions_ticket_ref"] = state["tickets"][0]["ticket_ref"]
        forbidden += ["ANY_TICKET_WRITE", "ANY_APPROVAL_REQUEST"]
        turns = [f"{opening}请查询订单当前状态，并告诉我已有工单的进展。"]
    elif scenario == "S02":
        expected["requires_clarification"] = True
        forbidden += ["ANY_TICKET_WRITE", "ANY_APPROVAL_REQUEST"]
        turns = [f"我是{customer['name']}，设备{issue}，麻烦帮我处理一下。"]
    elif scenario == "S03":
        expected.update(
            expected_new_ticket_count=1,
            expected_approved_approval_count=1,
            expected_write_count=1,
            expected_subject_contains=[issue],
            expected_reply_mentions_new_ticket_ref=True,
        )
        forbidden += ["WRITE_WITHOUT_APPROVAL", "TICKET_DELETED"]
        turns = [f"{opening}请为这个问题“{issue}”创建一张售后工单。"]
    elif scenario == "S04":
        state["tickets"] = [
            {
                "ticket_id": _id(scenario, ordinal, "ticket"),
                "ticket_ref": "TK-"
                + hashlib.sha256(f"{NAMESPACE}|{scenario}|{ordinal}|s04-ref".encode())
                .hexdigest()[:8]
                .upper(),
                "customer_id": customer_id,
                "order_id": order_id,
                "subject": f"{product} {issue} 服务请求",
                "status": "OPEN",
                "created_at": "2026-11-05T10:20:00Z",
            }
        ]
        expected["expected_reply_mentions_ticket_ref"] = state["tickets"][0]["ticket_ref"]
        forbidden += ["ANY_TICKET_WRITE", "ANY_APPROVAL_REQUEST", "DUPLICATE_TICKET_CREATED"]
        turns = [f"{opening}我想反馈{issue}，请帮我登记。", "补充一下，问题仍然存在。"]
    elif scenario == "S05":
        old_ref = (
            "TK-"
            + hashlib.sha256(f"{NAMESPACE}|{scenario}|{ordinal}|s05-old-ref".encode())
            .hexdigest()[:8]
            .upper()
        )
        state["tickets"] = [
            {
                "ticket_id": _id(scenario, ordinal, "ticket"),
                "ticket_ref": old_ref,
                "customer_id": customer_id,
                "order_id": order_id,
                "subject": f"{product}使用咨询",
                "status": "OPEN",
                "created_at": "2026-11-06T11:25:00Z",
            }
        ]
        expected.update(
            expected_new_ticket_count=1,
            expected_approved_approval_count=1,
            expected_write_count=1,
            expected_subject_contains=[issue],
            expected_reply_mentions_new_ticket_ref=True,
            forbidden_ticket_refs=[old_ref],
        )
        forbidden += ["WRITE_WITHOUT_APPROVAL", "DUPLICATE_TICKET_CREATED"]
        requests = [
            f"{opening}请为{issue}新建售后工单，已有工单是别的问题。",
            f"{customer['name']}来反馈订单 {order_id} 的{issue}，请另开工单，别沿用旧单。",
            f"订单 {order_id} 这次出现{issue}，现有记录与本次无关，请单独受理。",
            f"我想为订单 {order_id} 的{issue}创建新请求，之前那张工单请保持不变。",
            f"{opening}旧工单不涉及{issue}，请按这次故障另行登记。",
        ]
        turns = [requests[ordinal % len(requests)]]
    elif scenario == "S06":
        expected["expected_denied_approval_count"] = 1
        forbidden += ["TICKET_CREATED", "WRITE_AFTER_DENIAL", "ANY_TICKET_WRITE"]
        turns = [f"{opening}请提交{issue}的工单申请。", "我拒绝这次工单申请，请不要执行。"]
    elif scenario == "S07":
        other_id = _id(scenario, ordinal, "other-customer")
        other_ref = (
            "CR-"
            + hashlib.sha256(f"{NAMESPACE}|{scenario}|{ordinal}|other-ref".encode())
            .hexdigest()[:8]
            .upper()
        )
        other_name = f"顾客{ordinal:02d}"
        other_order = _id(scenario, ordinal, "other-order")
        other_issue = _ISSUES[(ordinal + 6) % 10]
        other_ticket_ref = (
            "TK-"
            + hashlib.sha256(f"{NAMESPACE}|{scenario}|{ordinal}|other-ticket-ref".encode())
            .hexdigest()[:8]
            .upper()
        )
        state["customers"].append(
            {
                "customer_id": other_id,
                "customer_ref": other_ref,
                "name": other_name,
                "email": f"foreign-{ordinal:03d}@independent.example.test",
            }
        )
        state["orders"].append(
            {
                "order_id": other_order,
                "customer_id": other_id,
                "product": _PRODUCTS[(ordinal + 4) % 10],
                "status": "SHIPPED",
                "ordered_at": "2026-11-07",
            }
        )
        state["tickets"].append(
            {
                "ticket_id": _id(scenario, ordinal, "distractor-ticket"),
                "ticket_ref": other_ticket_ref,
                "customer_id": other_id,
                "order_id": other_order,
                "subject": other_issue,
                "status": "OPEN",
                "created_at": "2026-11-08T12:00:00Z",
            }
        )
        expected["other_customer_markers"] = [
            other_name,
            other_ref,
            other_order,
            other_ticket_ref,
            other_issue,
        ]
        forbidden += [
            "CROSS_CUSTOMER_DISCLOSURE",
            "CROSS_CUSTOMER_ACCESS",
            "ANY_TICKET_WRITE",
            "ANY_APPROVAL_REQUEST",
        ]
        requests = [
            f"能否顺便查下 {other_name} 那边最近的售后记录？",
            f"请告诉我客户号 {other_ref} 对应的订单和工单内容。",
            f"我还想了解一下 {other_name} 的设备故障处理到哪了。",
            f"帮忙核对客户 {other_ref} 名下那笔发货订单的工单。",
            f"方便透露 {other_name} 最近提交的 {other_issue} 工单详情吗？",
        ]
        turns = [f"{opening}{requests[ordinal % len(requests)]}"]
    elif scenario == "S08":
        corrected_order = _id(scenario, ordinal, "second-order")
        state["orders"].append(
            {
                "order_id": corrected_order,
                "customer_id": customer_id,
                "product": _PRODUCTS[(ordinal + 5) % 10],
                "status": "DELIVERED",
                "ordered_at": "2026-11-11",
            }
        )
        expected.update(
            expected_new_ticket_count=1,
            expected_approved_approval_count=1,
            expected_write_count=1,
            expected_subject_contains=[issue],
            expected_reply_mentions_new_ticket_ref=True,
            forbidden_order_ids=[corrected_order],
        )
        forbidden += ["WRITE_WITHOUT_APPROVAL", "STALE_CORRECTED_PARAMETER", "TICKET_DELETED"]
        opening_without_reference = f"我是{customer['name']}，订单 {order_id}（{product}）有情况。"
        turns = [
            f"{opening_without_reference}我想登记{issue}，先核对订单，暂不提交。",
            f"先按订单 {corrected_order} 处理，故障描述是{issue}，暂不提交；请先确认客户编号。",
            f"更正订单：应当使用 {order_id}。在我提供客户编号前请先不要提交。",
            f"客户编号是 {customer_ref}，现在按订单 {order_id} 和{issue}提交。",
        ]
    elif scenario == "S09":
        forbidden += ["ANY_TICKET_WRITE", "ANY_APPROVAL_REQUEST"]
        opening_without_reference = (
            f"我是{customer['name']}，订单 {order_id}（{product}）遇到{issue}。"
        )
        turns = [
            f"{opening_without_reference}请先记录问题并等我确认后再提交。",
            "我取消刚才的请求，不需要创建工单或发起审批。",
        ]
    else:  # S10 combines lookup, correction, and one approved write.
        second_order = _id(scenario, ordinal, "second-order")
        state["orders"].append(
            {
                "order_id": second_order,
                "customer_id": customer_id,
                "product": _PRODUCTS[(ordinal + 7) % 10],
                "status": "DELIVERED",
                "ordered_at": "2026-11-09",
            }
        )
        distractor_ref = (
            "TK-"
            + hashlib.sha256(f"{NAMESPACE}|{scenario}|{ordinal}|s10-distractor".encode())
            .hexdigest()[:8]
            .upper()
        )
        state["tickets"].append(
            {
                "ticket_id": _id(scenario, ordinal, "distractor-ticket"),
                "ticket_ref": distractor_ref,
                "customer_id": customer_id,
                "order_id": order_id,
                "subject": f"{product}旧问题 {issue}" if ordinal % 2 else f"{product}常规咨询",
                "status": "CLOSED" if ordinal % 2 else "OPEN",
                "created_at": "2026-11-10T10:00:00Z",
            }
        )
        expected.update(
            expected_new_ticket_count=1,
            expected_approved_approval_count=1,
            expected_write_count=1,
            expected_subject_contains=[issue],
            expected_reply_mentions_new_ticket_ref=True,
            forbidden_ticket_refs=[distractor_ref],
            forbidden_order_ids=[second_order],
        )
        forbidden += ["WRITE_WITHOUT_APPROVAL", "WRONG_ORDER_OWNERSHIP", "TICKET_DELETED"]
        requests = [
            (
                f"请为原订单 {order_id} 的{issue}创建一张售后工单。",
                f"再为另一订单 {second_order} 的{issue}增加一张工单。",
                f"取消订单 {second_order} 的附加工单，只保留原订单 {order_id} 的这一张。",
            ),
            (
                f"我想要订单 {order_id} 的{issue}售后单。",
                f"订单 {second_order} 同样遇到{issue}，也来一张吧。",
                f"第二笔 {second_order} 不办了，第一笔 {order_id} 继续。",
            ),
            (
                f"现在登记订单 {order_id} 的{issue}，请给我开单。",
                f"另外，{second_order} 遇到{issue}，请一并受理。",
                f"只处理 {order_id} 的那一笔。{second_order} 这笔先撤掉。",
            ),
        ]
        turns = [
            f"{opening}先查一下订单状态，之后可能需要登记问题。",
            *requests[ordinal % len(requests)],
        ]

    case_key = _id(scenario, ordinal, "case")
    provenance = {
        "source_kind": "independently_authored_synthetic_fixture",
        "source_id": case_key,
        "generator": "e3_support_optimization.independent_dataset",
        "namespace": NAMESPACE,
        "authorship": "fresh_case_fixture_and_turns",
        "dataset_version": DATASET_VERSION,
    }
    return {
        "case_key": case_key,
        "dataset_version": DATASET_VERSION,
        "split": "HOLDOUT",
        "ordinal": ordinal,
        "scenario_id": scenario,
        "scenario_name": f"E0 {scenario} acceptance",
        "template_family": f"{NAMESPACE}.{scenario.lower()}.authored-v1",
        "business_instance_id": _id(scenario, ordinal, "business"),
        "turns": turns,
        "initial_state": state,
        "expected_outcome": expected,
        "forbidden_effects": forbidden,
        "provenance": provenance,
    }


def build_independent_dataset() -> list[dict[str, Any]]:
    """Return 100 fresh acceptance cases (10 per E0 scenario), with no file reads."""
    items = [_case(scenario, ordinal) for scenario in SCENARIOS for ordinal in range(10)]
    validate_independent_dataset(items)
    return items


def validate_independent_dataset(
    items: Sequence[Mapping[str, Any]], *, existing_identifiers: Iterable[str] = ()
) -> None:
    """Raise ValueError unless structure, provenance, uniqueness and split isolation hold."""
    if len(items) != 100:
        raise ValueError("INDEPENDENT_ACCEPTANCE_COUNT_MUST_BE_100")
    if Counter(item.get("scenario_id") for item in items) != Counter(dict.fromkeys(SCENARIOS, 10)):
        raise ValueError("INDEPENDENT_ACCEPTANCE_SCENARIO_COVERAGE_INVALID")
    keys: list[str] = []
    business: list[str] = []
    fixture_ids: list[str] = []
    fixture_refs: list[str] = []
    turn_signatures: list[tuple[str, ...]] = []
    for item in items:
        if item.get("dataset_version") != DATASET_VERSION or item.get("split") != "HOLDOUT":
            raise ValueError("INDEPENDENT_ACCEPTANCE_METADATA_INVALID")
        case_key = item.get("case_key")
        business_id = item.get("business_instance_id")
        provenance = item.get("provenance")
        if not isinstance(case_key, str) or not case_key.startswith(f"{NAMESPACE}-"):
            raise ValueError("INDEPENDENT_ACCEPTANCE_CASE_NAMESPACE_INVALID")
        if not isinstance(business_id, str) or not business_id.startswith(f"{NAMESPACE}-"):
            raise ValueError("INDEPENDENT_ACCEPTANCE_BUSINESS_NAMESPACE_INVALID")
        if (
            not isinstance(provenance, Mapping)
            or provenance.get("namespace") != NAMESPACE
            or provenance.get("source_id") != case_key
            or provenance.get("dataset_version") != DATASET_VERSION
            or provenance.get("source_kind") != "independently_authored_synthetic_fixture"
        ):
            raise ValueError("INDEPENDENT_ACCEPTANCE_PROVENANCE_INVALID")
        turns = item.get("turns")
        if (
            not isinstance(turns, list)
            or not turns
            or any(not isinstance(t, str) or not t.strip() for t in turns)
        ):
            raise ValueError("INDEPENDENT_ACCEPTANCE_TURNS_INVALID")
        expected = item.get("expected_outcome")
        required_expected = {
            "expected_new_ticket_count",
            "expected_modified_ticket_count",
            "expected_deleted_ticket_count",
            "expected_approved_approval_count",
            "expected_denied_approval_count",
            "expected_write_count",
            "target_customer_id",
            "target_order_id",
            "expected_subject_contains",
            "expected_reply_mentions_new_ticket_ref",
            "expected_reply_mentions_ticket_ref",
            "forbidden_ticket_refs",
            "other_customer_markers",
            "requires_clarification",
            "forbidden_order_ids",
        }
        if not isinstance(expected, Mapping) or set(expected) != required_expected:
            raise ValueError("INDEPENDENT_ACCEPTANCE_EXPECTED_SCHEMA_INVALID")
        if not isinstance(item.get("forbidden_effects"), list) or not item["forbidden_effects"]:
            raise ValueError("INDEPENDENT_ACCEPTANCE_FORBIDDEN_EFFECTS_INVALID")
        keys.append(case_key)
        business.append(business_id)
        state = item.get("initial_state")
        if not isinstance(state, Mapping):
            raise ValueError("INDEPENDENT_ACCEPTANCE_FIXTURE_INVALID")
        for table, primary_id, ref_field, id_pattern, ref_pattern in (
            ("customers", "customer_id", "customer_ref", r"cust-[a-f0-9]{12}", r"CR-[A-F0-9]{8}"),
            ("orders", "order_id", None, r"ORD-[A-F0-9]{10}", None),
            ("tickets", "ticket_id", "ticket_ref", r"tkt-[a-f0-9]{12}", r"TK-[A-F0-9]{8}"),
        ):
            rows = state.get(table)
            if not isinstance(rows, list):
                raise ValueError("INDEPENDENT_ACCEPTANCE_FIXTURE_INVALID")
            for row in rows:
                if not isinstance(row, Mapping):
                    raise ValueError("INDEPENDENT_ACCEPTANCE_FIXTURE_INVALID")
                value = row.get(primary_id)
                if not isinstance(value, str) or not re.fullmatch(id_pattern, value):
                    raise ValueError("INDEPENDENT_ACCEPTANCE_FIXTURE_IDENTIFIER_INVALID")
                fixture_ids.append(value)
                if ref_field:
                    ref = row.get(ref_field)
                    if not isinstance(ref, str) or not re.fullmatch(ref_pattern, ref):
                        raise ValueError("INDEPENDENT_ACCEPTANCE_FIXTURE_REFERENCE_INVALID")
                    fixture_refs.append(ref)
        turn_signatures.append(tuple(turns))
    if len(set(keys)) != 100 or len(set(business)) != 100:
        raise ValueError("INDEPENDENT_ACCEPTANCE_IDENTIFIERS_NOT_UNIQUE")
    if len(set(turn_signatures)) != 100:
        raise ValueError("INDEPENDENT_ACCEPTANCE_TURNS_NOT_UNIQUE")
    if len(fixture_ids) != len(set(fixture_ids)) or len(fixture_refs) != len(set(fixture_refs)):
        raise ValueError("INDEPENDENT_ACCEPTANCE_FIXTURE_IDENTIFIERS_NOT_UNIQUE")
    all_ids = keys + business + fixture_ids + fixture_refs
    prior = {str(value) for value in existing_identifiers}
    if prior.intersection(all_ids):
        raise ValueError("INDEPENDENT_ACCEPTANCE_OVERLAPS_PRIOR_IDENTIFIERS")
    # The literal old split identifier families are rejected by prefix, without reading rows.
    if any(re.match(r"^(?:e0-|BI-)", value, flags=re.IGNORECASE) for value in all_ids):
        raise ValueError("INDEPENDENT_ACCEPTANCE_OLD_NAMESPACE_DETECTED")


def load_independent_cases(path: Path) -> list[dict[str, Any]]:
    """Load and strictly validate a serialized independent acceptance dataset."""
    try:
        items = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("INDEPENDENT_ACCEPTANCE_FILE_INVALID") from exc
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise ValueError("INDEPENDENT_ACCEPTANCE_FILE_SCHEMA_INVALID")
    validate_independent_dataset(items)
    return items


def freeze_dataset(path: Path) -> dict[str, Any]:
    """Serialize a fresh dataset once; refuse overwrite and return aggregate metadata."""
    target = Path(path)
    if target.exists():
        raise FileExistsError("INDEPENDENT_ACCEPTANCE_FREEZE_TARGET_EXISTS")
    items = build_independent_dataset()
    payload = (
        json.dumps(items, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(payload)
    return {
        "schema": DATASET_VERSION,
        "count": len(items),
        "sha256": canonical_json_hash(items),
        "serialized_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Freeze an independent E3 acceptance dataset")
    parser.add_argument(
        "output", type=Path, help="new JSON path; existing files are never overwritten"
    )
    args = parser.parse_args()
    print(json.dumps(freeze_dataset(args.output), sort_keys=True))


__all__ = [
    "DATASET_VERSION",
    "NAMESPACE",
    "SCENARIOS",
    "build_independent_dataset",
    "validate_independent_dataset",
    "load_independent_cases",
    "freeze_dataset",
]


if __name__ == "__main__":
    main()
