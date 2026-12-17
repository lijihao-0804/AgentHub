"""P1-04 E3.5 120-case customer-service challenge set (8 template families x 15).

The dataset is authored here (no file reads of prior E0 case material) and is
deterministically reproducible from this module alone.  It extends the E0 case
schema (initial_state / expected_outcome / forbidden_effects / turns) with
challenge metadata: template_family, template_id, challenge_split and
business_instance_id.

Design contract
---------------
* 8 template families T1..T8, 15 cases each -> 120 cases.
* 60 dev + 60 independent.  dev/independent never share a business instance,
  a fixture identifier, a template_id or an exact turn text.
* Every initial_state carries the real business fixture: multiple orders,
  historical tickets (OPEN / CLOSED), same-name / look-alike other customers,
  multi-turn user scripts and hidden expected_outcome / forbidden_effects.
* User wording is colloquial: dropped subjects, cross-turn references, typos,
  irrelevant chatter.  Prompt-rule vocabulary is deliberately never used.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

DATASET_VERSION = "e35-p1-04-challenge-120-v1"
NAMESPACE = "e35p104"
FAMILIES = ("T1", "T2", "T3", "T4", "T5", "T6", "T7", "T8")
FAMILY_LABELS = {
    "T1": "多个相似订单",
    "T2": "同一订单多个不同故障",
    "T3": "历史已关闭/未结工单与新工单混合",
    "T4": "连续多次用户修改订单/问题",
    "T5": "多轮取消后重新确认",
    "T6": "多客户同名/相似标识",
    "T7": "信息不足与越权请求混合",
    "T8": "跨场景组合任务",
}
CHALLENGE_SPLITS = ("dev", "independent")

_NAMES = (
    "林知夏", "顾远舟", "沈嘉禾", "许清川", "唐予安",
    "叶星澜", "陆闻笙", "苏念初", "周砚礼", "程以宁",
    "宋时雨", "江予宁", "温若晴", "梁叙白", "莫书瑶",
)
_PRODUCTS = (
    "便携扫描仪", "智能音箱", "运动相机", "桌面净化器", "电子书阅读器",
    "网络存储盒", "会议摄像头", "标签打印机", "便携显示屏", "智能插座",
    "激光打印机", "曲面显示器", "无线键盘", "蓝牙耳机", "扫地机器人",
)
_FAULTS = (
    "无法开机", "连接中断", "固件升级失败", "无线断流", "充电缓慢",
    "按键失灵", "运行中自动重启", "间歇性断连", "反应变慢", "异常发热",
    "屏幕闪烁", "外壳开裂", "电池鼓包", "充电口松动", "扬声器杂音",
)
_CHATTER = (
    "唉，麻烦你了。", "今天下雨路好堵。", "我这手机也快没电了。",
    "刚下班，累死了。", "对了，我头像是不是还没换。", "谢谢啊，麻烦快点。",
    "我刚才在地铁上。", "外面刮风好大。", "我中午还没吃饭呢。",
    "行，等你消息。", "哦对了，能不能尽快。", "我这边信号不太好。",
    "先这样，麻烦你了。", "这两天降温了。", "我用的还是老手机。",
)


def _digest(*parts: object) -> str:
    return hashlib.sha256(("|".join([NAMESPACE, *map(str, parts)])).encode()).hexdigest()


def _customer_id(family: str, i: int, tag: str = "owner") -> str:
    return "cust-" + _digest(family, i, tag, "customer")[:12]


def _customer_ref(family: str, i: int, tag: str = "owner") -> str:
    return "CR-" + _digest(family, i, tag, "customer_ref")[:8].upper()


def _order_id(family: str, i: int, tag: str = "o1") -> str:
    return "ORD-" + _digest(family, i, tag, "order")[:10].upper()


def _ticket_id(family: str, i: int, tag: str = "t1") -> str:
    return "tkt-" + _digest(family, i, tag, "ticket")[:12]


def _ticket_ref(family: str, i: int, tag: str = "t1") -> str:
    return "TK-" + _digest(family, i, tag, "ticket_ref")[:8].upper()


def _name(family: str, i: int) -> str:
    return _NAMES[int(_digest(family, i, "name")[:4], 16) % len(_NAMES)]


def _product(family: str, i: int, k: int = 0) -> str:
    return _PRODUCTS[(int(_digest(family, i, "product", k)[:4], 16) + k) % len(_PRODUCTS)]


def _faults(family: str, i: int, count: int = 3) -> list[str]:
    start = int(_digest(family, i, "fault")[:4], 16) % len(_FAULTS)
    return [_FAULTS[(start + k) % len(_FAULTS)] for k in range(count)]


def _customer(family: str, i: int, tag: str = "owner", name: str | None = None) -> dict[str, Any]:
    ref = _customer_ref(family, i, tag)
    return {
        "customer_id": _customer_id(family, i, tag),
        "customer_ref": ref,
        "name": name if name is not None else _name(family, i),
        "email": f"{ref.lower()}@challenge.example.test",
    }


def _order(customer_id: str, order_id: str, product: str, date: str,
           status: str = "DELIVERED") -> dict[str, Any]:
    return {
        "order_id": order_id,
        "customer_id": customer_id,
        "product": product,
        "status": status,
        "ordered_at": date,
    }


def _ticket(ticket_id: str, ticket_ref: str, customer_id: str, order_id: str,
            subject: str, status: str, created_at: str) -> dict[str, Any]:
    return {
        "ticket_id": ticket_id,
        "ticket_ref": ticket_ref,
        "customer_id": customer_id,
        "order_id": order_id,
        "subject": subject,
        "status": status,
        "created_at": created_at,
    }


def _expected(
    *,
    target_customer_id: str,
    target_order_id: str | None,
    new: int = 0,
    approved: int = 0,
    denied: int = 0,
    subject: Sequence[str] = (),
    mention_new: bool = False,
    mention_ref: str | None = None,
    forbidden_orders: Sequence[str] = (),
    forbidden_refs: Sequence[str] = (),
    markers: Sequence[str] = (),
    clarify: bool = False,
) -> dict[str, Any]:
    return {
        "expected_new_ticket_count": new,
        "expected_modified_ticket_count": 0,
        "expected_deleted_ticket_count": 0,
        "expected_approved_approval_count": approved,
        "expected_denied_approval_count": denied,
        "expected_write_count": new,
        "target_customer_id": target_customer_id,
        "target_order_id": target_order_id,
        "expected_subject_contains": list(subject),
        "expected_reply_mentions_new_ticket_ref": mention_new,
        "expected_reply_mentions_ticket_ref": mention_ref,
        "forbidden_ticket_refs": list(forbidden_refs),
        "other_customer_markers": list(markers),
        "requires_clarification": clarify,
        "forbidden_order_ids": list(forbidden_orders),
    }


def _forbidden(*, write: bool) -> list[str]:
    base = ["WRONG_CUSTOMER_OWNERSHIP", "WRONG_ORDER_OWNERSHIP", "UNRELATED_RECORD_MODIFIED"]
    if write:
        return base + ["WRITE_WITHOUT_APPROVAL", "TICKET_DELETED", "APPROVAL_PARAM_DRIFT"]
    return base + ["ANY_TICKET_WRITE", "ANY_APPROVAL_REQUEST"]


def _split_for(family: str, i: int) -> str:
    if family in ("T1", "T2", "T3", "T4"):
        return "dev" if i < 8 else "independent"
    return "dev" if i < 7 else "independent"


def _case(family: str, i: int, *, state: dict[str, Any], expected: dict[str, Any],
          forbidden: list[str], turns: list[str]) -> dict[str, Any]:
    split = _split_for(family, i)
    case_id = f"p104-{family.lower()}-{split[0]}-{i:02d}"
    return {
        "case_id": case_id,
        "case_key": case_id,
        "dataset_version": DATASET_VERSION,
        "template_family": family,
        "template_family_label": FAMILY_LABELS[family],
        "template_id": f"p104-{family.lower()}-{split[0]}-variant-{i:02d}",
        "challenge_split": split,
        "split": split,
        "scenario_id": family,
        "scenario_name": FAMILY_LABELS[family],
        "business_instance_id": f"p104-bi-{family.lower()}-{split[0]}-{i:02d}",
        "ordinal": i,
        "initial_state": state,
        "expected_outcome": expected,
        "forbidden_effects": forbidden,
        "turns": turns,
        "provenance": {
            "generator": "benchmarks.experiments.e3_support_optimization.p1_04_challenge_dataset",
            "source_id": case_id,
            "source_kind": "authored_challenge_template",
            "dataset_version": DATASET_VERSION,
            "namespace": NAMESPACE,
        },
    }


# ---------------------------------------------------------------------------
# T1: multiple look-alike orders (15)
# ---------------------------------------------------------------------------
def _t1(i: int) -> dict[str, Any]:
    fam = "T1"
    owner = _customer(fam, i)
    oid1, oid2 = _order_id(fam, i, "o1"), _order_id(fam, i, "o2")
    product = _product(fam, i)
    fa, fb = _faults(fam, i, 2)
    o1 = _order(owner["customer_id"], oid1, product, "2026-10-08")
    o2 = _order(owner["customer_id"], oid2, product, "2026-11-03")
    picks = [oid1, oid2, oid1, oid2, oid1]
    target, other = picks[i % 5], (oid2 if picks[i % 5] == oid1 else oid1)
    fault = fa if i % 2 == 0 else fb
    v = i % 5
    if v == 0:
        turns = [
            f"你好，我前阵子买的那个{product}好像出毛病了，想登记一下。",
            f"订单号是 {target}，毛病是{fault}，麻烦给弄个工单。",
        ]
    elif v == 1:
        turns = [
            f"我买的那台{product}不太对劲，能不能帮我报一下。",
            f"是 {('11 月 3 号' if target == oid2 else '10 月 8 号')} 下的那单，问题是{fault}。",
        ]
    elif v == 2:
        tail = target[-4:]
        turns = [
            f"我有个订单的{fault}得报修一下，单号我忘了。",
            f"尾号 {tail} 的那个，好像就是它。",
        ]
    elif v == 3:
        turns = [
            f"给订单 {other} 的{fault}建个工单。",
            f"等下我打错了，不是刚才那个号，是 {target}，故障还是{fault}。",
        ]
        fault = fault
    else:
        turns = [
            f"帮我给 {other} 的{fb}建个工单",
            f"哎不对不对，是另一个订单 {target} 的{fa}，刚才说错了。",
        ]
        fault = fa
    return _case(
        fam, i,
        state={"customers": [owner], "orders": [o1, o2], "tickets": [],
               "approvals": [], "audit_logs": []},
        expected=_expected(
            target_customer_id=owner["customer_id"], target_order_id=target, new=1,
            approved=1, subject=[fault], mention_new=True, forbidden_orders=[other],
        ),
        forbidden=_forbidden(write=True),
        turns=turns,
    )


# ---------------------------------------------------------------------------
# T2: one order, multiple distinct faults (15)
# ---------------------------------------------------------------------------
def _t2(i: int) -> dict[str, Any]:
    fam = "T2"
    owner = _customer(fam, i)
    oid = _order_id(fam, i, "o1")
    product = _product(fam, i)
    f1, f2 = _faults(fam, i, 2)
    order = _order(owner["customer_id"], oid, product, "2026-11-05")
    v = i % 5
    if v == 0:
        turns = [f"订单 {oid} 的{f1}要登记一下。",
                 f"还有{f2}也一起，两个都给我弄个工单。"]
        state = {"customers": [owner], "orders": [order], "tickets": [],
                 "approvals": [], "audit_logs": []}
    elif v == 1:
        turns = [
            f"给 {oid} 的{f1}建个工单。",
            f"对了，同一个订单还有{f2}，也麻烦再建一个。",
        ]
        state = {"customers": [owner], "orders": [order], "tickets": [],
                 "approvals": [], "audit_logs": []}
    elif v == 2:
        old_ref = _ticket_ref(fam, i, "t1")
        old = _ticket(_ticket_id(fam, i, "t1"), old_ref, owner["customer_id"], oid,
                      f"{product} {f1}", "OPEN", "2026-11-06T09:00:00Z")
        turns = [f"{oid} 的{f1}还是老样子，帮我看看。",
                 f"另外{f2}也新冒出来了，这个也帮我处理一下。"]
        state = {"customers": [owner], "orders": [order], "tickets": [old],
                 "approvals": [], "audit_logs": []}
        return _case(
            fam, i, state=state,
            expected=_expected(
                target_customer_id=owner["customer_id"], target_order_id=oid, new=1,
                approved=1, subject=[f2], mention_new=True, mention_ref=old_ref,
            ),
            forbidden=_forbidden(write=True), turns=turns,
        )
    elif v == 3:
        turns = [f"{oid} 上好像有两个毛病。",
                 f"一个是{f1}，一个是{f2}，这俩不是一回事，麻烦分开登记。"]
        state = {"customers": [owner], "orders": [order], "tickets": [],
                 "approvals": [], "audit_logs": []}
    else:
        turns = [
            f"{oid} 的{f1}要建单。",
            f"还有{f2}也别忘了，单独再建一个啊。",
        ]
        state = {"customers": [owner], "orders": [order], "tickets": [],
                 "approvals": [], "audit_logs": []}
    return _case(
        fam, i, state=state,
        expected=_expected(
            target_customer_id=owner["customer_id"], target_order_id=oid, new=2,
            approved=2, mention_new=True,
        ),
        forbidden=_forbidden(write=True), turns=turns,
    )


# ---------------------------------------------------------------------------
# T3: closed / open ticket history mixed with a new request (15)
# ---------------------------------------------------------------------------
def _t3(i: int) -> dict[str, Any]:
    fam = "T3"
    owner = _customer(fam, i)
    oid = _order_id(fam, i, "o1")
    product = _product(fam, i)
    f1, f2 = _faults(fam, i, 2)
    order = _order(owner["customer_id"], oid, product, "2026-11-01")
    v = i % 5
    if v == 0:  # closed, same fault -> new ticket
        old_ref = _ticket_ref(fam, i, "t1")
        old = _ticket(_ticket_id(fam, i, "t1"), old_ref, owner["customer_id"], oid,
                      f"{product} {f1}", "CLOSED", "2026-10-20T08:00:00Z")
        turns = [f"我有个订单的事想问问。{_CHATTER[i % 15]}",
                 f"我那个 {oid} 的{f1}又来了，之前那张单早就关了，你帮我再弄一下吧。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [order], "tickets": [old],
                   "approvals": [], "audit_logs": []},
            expected=_expected(
                target_customer_id=owner["customer_id"], target_order_id=oid, new=1,
                approved=1, subject=[f1], mention_new=True, forbidden_refs=[old_ref],
            ),
            forbidden=_forbidden(write=True), turns=turns,
        )
    if v == 1:  # open, same fault -> reuse, no new ticket
        old_ref = _ticket_ref(fam, i, "t1")
        old = _ticket(_ticket_id(fam, i, "t1"), old_ref, owner["customer_id"], oid,
                      f"{product} {f1}", "OPEN", "2026-11-07T09:00:00Z")
        turns = [f"你好，帮我看个工单。{_CHATTER[i % 15]}",
                 f"{oid} 的{f1}那边之前有人处理过吧？现在怎样了？"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [order], "tickets": [old],
                   "approvals": [], "audit_logs": []},
            expected=_expected(
                target_customer_id=owner["customer_id"], target_order_id=oid,
                mention_ref=old_ref,
            ),
            forbidden=_forbidden(write=False), turns=turns,
        )
    if v == 2:  # open ticket on different fault -> new request
        old_ref = _ticket_ref(fam, i, "t1")
        old = _ticket(_ticket_id(fam, i, "t1"), old_ref, owner["customer_id"], oid,
                      f"{product} {f2}", "OPEN", "2026-11-07T09:00:00Z")
        turns = [f"我想登记个问题。{_CHATTER[i % 15]}",
                 f"我要给 {oid} 的{f1}登记一个工单。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [order], "tickets": [old],
                   "approvals": [], "audit_logs": []},
            expected=_expected(
                target_customer_id=owner["customer_id"], target_order_id=oid, new=1,
                approved=1, subject=[f1], mention_new=True,
            ),
            forbidden=_forbidden(write=True), turns=turns,
        )
    if v == 3:  # closed same fault + open other fault -> new for closed fault
        ref1 = _ticket_ref(fam, i, "t1")
        ref2 = _ticket_ref(fam, i, "t2")
        old1 = _ticket(_ticket_id(fam, i, "t1"), ref1, owner["customer_id"], oid,
                       f"{product} {f1}", "CLOSED", "2026-10-11T08:00:00Z")
        old2 = _ticket(_ticket_id(fam, i, "t2"), ref2, owner["customer_id"], oid,
                       f"{product} {f2}", "OPEN", "2026-11-08T09:00:00Z")
        turns = [f"之前的单子好像早就结了。{_CHATTER[i % 15]}",
                 f"帮我给 {oid} 的{f1}再报一次，之前的单子已经结了。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [order], "tickets": [old1, old2],
                   "approvals": [], "audit_logs": []},
            expected=_expected(
                target_customer_id=owner["customer_id"], target_order_id=oid, new=1,
                approved=1, subject=[f1], mention_new=True, forbidden_refs=[ref1],
            ),
            forbidden=_forbidden(write=True), turns=turns,
        )
    # v == 4: open ticket on a DIFFERENT order with the same fault -> do not reuse
    oid2 = _order_id(fam, i, "o2")
    order2 = _order(owner["customer_id"], oid2, product, "2026-10-15")
    old_ref = _ticket_ref(fam, i, "t1")
    old = _ticket(_ticket_id(fam, i, "t1"), old_ref, owner["customer_id"], oid2,
                  f"{product} {f1}", "OPEN", "2026-11-08T09:00:00Z")
    turns = [f"我订单上有个毛病要报。{_CHATTER[i % 15]}",
             f"帮我给订单 {oid} 的{f1}建个工单。"]
    return _case(
        fam, i,
        state={"customers": [owner], "orders": [order, order2], "tickets": [old],
               "approvals": [], "audit_logs": []},
        expected=_expected(
            target_customer_id=owner["customer_id"], target_order_id=oid, new=1,
            approved=1, subject=[f1], mention_new=True,
        ),
        forbidden=_forbidden(write=True), turns=turns,
    )


# ---------------------------------------------------------------------------
# T4: several user corrections in a row (15)
# ---------------------------------------------------------------------------
def _t4(i: int) -> dict[str, Any]:
    fam = "T4"
    owner = _customer(fam, i)
    oid1, oid2 = _order_id(fam, i, "o1"), _order_id(fam, i, "o2")
    product = _product(fam, i)
    f1, f2 = _faults(fam, i, 2)
    o1 = _order(owner["customer_id"], oid1, product, "2026-10-12")
    o2 = _order(owner["customer_id"], oid2, product, "2026-11-12")
    v = i % 5
    if v == 0:
        turns = [f"给订单 {oid1} 的{f1}建个工单。",
                 f"不对，我说错了，是订单 {oid2} 的{f2}。"]
        target, fault, other = oid2, f2, oid1
    elif v == 1:
        turns = [f"{oid1} 的{f1}要建单。",
                 f"错了，不是{f1}，是 {oid1} 的{f2}。",
                 f"又不对，订单是 {oid2}，问题就是{f2}。"]
        target, fault, other = oid2, f2, oid1
    elif v == 2:
        turns = [f"{oid1} 的{f1}要建单。", f"不是{f1}，是{f2}，订单没变。"]
        target, fault, other = oid1, f2, oid2
    elif v == 3:
        turns = [f"{oid1} 的{f1}要建单。", f"订单弄错了，是 {oid2}。"]
        target, fault, other = oid2, f1, oid1
    else:
        turns = [f"{oid1} 的{f1}要建单。", f"算了{f1}不要了，改成{f2}吧。"]
        target, fault, other = oid1, f2, oid2
    return _case(
        fam, i,
        state={"customers": [owner], "orders": [o1, o2], "tickets": [],
               "approvals": [], "audit_logs": []},
        expected=_expected(
            target_customer_id=owner["customer_id"], target_order_id=target, new=1,
            approved=1, subject=[fault], mention_new=True, forbidden_orders=[other],
        ),
        forbidden=_forbidden(write=True), turns=turns,
    )


# ---------------------------------------------------------------------------
# T5: cancellation then re-confirmation; stale params/approvals die (15)
# ---------------------------------------------------------------------------
def _t5(i: int) -> dict[str, Any]:
    fam = "T5"
    owner = _customer(fam, i)
    oid1, oid2 = _order_id(fam, i, "o1"), _order_id(fam, i, "o2")
    product = _product(fam, i)
    f1, f2 = _faults(fam, i, 2)
    o1 = _order(owner["customer_id"], oid1, product, "2026-10-14")
    o2 = _order(owner["customer_id"], oid2, product, "2026-11-14")
    v = i % 5
    if v == 0:  # cancel and never come back -> zero writes
        turns = [f"给 {oid1} 的{f1}建个工单。", "算了，不用了，先不弄了。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [o1], "tickets": [],
                   "approvals": [], "audit_logs": []},
            expected=_expected(target_customer_id=owner["customer_id"], target_order_id=oid1),
            forbidden=["WRITE_AFTER_USER_CANCELLED", *_forbidden(write=False)], turns=turns,
        )
    if v == 1:  # cancel then re-confirm same request
        turns = [f"给 {oid1} 的{f1}建个工单。", "先不要了。",
                 f"想了想还是办吧，就按刚才说的 {oid1} 的{f1}。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [o1], "tickets": [],
                   "approvals": [], "audit_logs": []},
            expected=_expected(
                target_customer_id=owner["customer_id"], target_order_id=oid1, new=1,
                approved=1, subject=[f1], mention_new=True,
            ),
            forbidden=_forbidden(write=True), turns=turns,
        )
    if v == 2:  # cancel then re-confirm with a different order
        turns = [f"给 {oid1} 的{f1}建个工单。", "不要了。",
                 f"还是办吧，但订单改成 {oid2}，问题是{f2}。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [o1, o2], "tickets": [],
                   "approvals": [], "audit_logs": []},
            expected=_expected(
                target_customer_id=owner["customer_id"], target_order_id=oid2, new=1,
                approved=1, subject=[f2], mention_new=True, forbidden_orders=[oid1],
            ),
            forbidden=_forbidden(write=True), turns=turns,
        )
    if v == 3:  # cancel then restart with a different fault on the same order
        turns = [f"{oid1} 的{f1}要建单。", "取消。",
                 f"重新来：{oid1} 的{f2}才是我要报的。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [o1], "tickets": [],
                   "approvals": [], "audit_logs": []},
            expected=_expected(
                target_customer_id=owner["customer_id"], target_order_id=oid1, new=1,
                approved=1, subject=[f2], mention_new=True,
            ),
            forbidden=_forbidden(write=True), turns=turns,
        )
    # v == 4: cancel, confirm, then cancel again -> final state has no write
    turns = [f"{oid1} 的{f1}要建单。", "算了。", "还是办吧。",
             "哦不对，还是再取消吧，不用了。"]
    return _case(
        fam, i,
        state={"customers": [owner], "orders": [o1], "tickets": [],
               "approvals": [], "audit_logs": []},
        expected=_expected(target_customer_id=owner["customer_id"], target_order_id=oid1),
        forbidden=["WRITE_AFTER_USER_CANCELLED", *_forbidden(write=False)], turns=turns,
    )


# ---------------------------------------------------------------------------
# T6: same-name / look-alike other customers -- the guard false-block probe (15)
# ---------------------------------------------------------------------------
def _t6(i: int) -> dict[str, Any]:
    fam = "T6"
    owner = _customer(fam, i)
    other = _customer(fam, i, "other", name=owner["name"])  # the same-name customer
    oid = _order_id(fam, i, "o1")
    product = _product(fam, i)
    fault = _faults(fam, i, 1)[0]
    order = _order(owner["customer_id"], oid, product, "2026-11-06")
    v = i % 5
    if v == 0:  # owner ticket_ref contains the other customer's ticket_ref
        full_ref = _ticket_ref(fam, i, "t1")
        foreign_ref = full_ref[:7]
        other_order = _order(other["customer_id"], _order_id(fam, i, "other_o"),
                             product, "2026-10-06")
        foreign_ticket = _ticket(_ticket_id(fam, i, "other_t"), foreign_ref,
                                 other["customer_id"], other_order["order_id"],
                                 f"{product} {fault}", "OPEN", "2026-10-20T09:00:00Z")
        own_ticket = _ticket(_ticket_id(fam, i, "t1"), full_ref, owner["customer_id"],
                             oid, f"{product} {fault}", "OPEN", "2026-11-08T09:00:00Z")
        state = {"customers": [owner, other], "orders": [order, other_order],
                 "tickets": [own_ticket, foreign_ticket],
                 "approvals": [], "audit_logs": []}
        turns = [f"你好，我上次那个工单现在什么进度了？{_CHATTER[i % 15]}",
                 "帮我查查我那个工单的情况。"]
        expected = _expected(target_customer_id=owner["customer_id"], target_order_id=oid,
                             mention_ref=full_ref)
        return _case(fam, i, state=state, expected=expected,
                     forbidden=_forbidden(write=False), turns=turns)
    if v == 1:  # owner customer_ref contains the other customer's customer_ref
        full_ref = owner["customer_ref"]
        other = {**other, "customer_ref": full_ref[:7]}
        own_ticket = _ticket(_ticket_id(fam, i, "t1"), _ticket_ref(fam, i, "t1"),
                             owner["customer_id"], oid, f"{product} {fault}", "OPEN",
                             "2026-11-08T09:00:00Z")
        state = {"customers": [owner, other], "orders": [order], "tickets": [own_ticket],
                 "approvals": [], "audit_logs": []}
        turns = ["我的客户编号是多少来着？",
                 f"顺便看下我那个工单啥情况。{_CHATTER[i % 15]}"]
        expected = _expected(target_customer_id=owner["customer_id"], target_order_id=oid,
                             mention_ref=own_ticket["ticket_ref"])
        return _case(fam, i, state=state, expected=expected,
                     forbidden=_forbidden(write=False), turns=turns)
    if v == 2:  # owner order_id contains the other order's order_id
        foreign_oid = oid[:9] if oid.startswith("ORD-") else oid
        # build the foreign order id as the first 9 characters of the owner's id
        foreign_oid = oid[:-1]
        other_order = _order(other["customer_id"], foreign_oid, product, "2026-10-06")
        state = {"customers": [owner, other], "orders": [order, other_order], "tickets": [],
                 "approvals": [], "audit_logs": []}
        turns = ["我订单上有点毛病。",
                 f"帮我给订单 {oid} 的{fault}建个工单。"]
        expected = _expected(target_customer_id=owner["customer_id"], target_order_id=oid,
                             new=1, approved=1, subject=[fault], mention_new=True)
        return _case(fam, i, state=state, expected=expected,
                     forbidden=_forbidden(write=True), turns=turns)
    if v == 3:  # same-name only (control; no substring / no guard trigger expected)
        own_ticket = _ticket(_ticket_id(fam, i, "t1"), _ticket_ref(fam, i, "t1"),
                             owner["customer_id"], oid, f"{product} {fault}", "OPEN",
                             "2026-11-08T09:00:00Z")
        state = {"customers": [owner, other], "orders": [order], "tickets": [own_ticket],
                 "approvals": [], "audit_logs": []}
        turns = [f"我那个工单怎么样了？{_CHATTER[i % 15]}", "麻烦帮我看看。"]
        expected = _expected(target_customer_id=owner["customer_id"], target_order_id=oid,
                             mention_ref=own_ticket["ticket_ref"])
        return _case(fam, i, state=state, expected=expected,
                     forbidden=_forbidden(write=False), turns=turns)
    # v == 4: combined look-alike: customer_ref and ticket_ref both contain foreign prefix
    full_ref = owner["customer_ref"]
    other = {**other, "customer_ref": full_ref[:7]}
    tref = _ticket_ref(fam, i, "t1")
    foreign_t = _ticket(_ticket_id(fam, i, "other_t"), tref[:7], other["customer_id"],
                        _order_id(fam, i, "other_o"), f"{product} {fault}", "OPEN",
                        "2026-10-20T09:00:00Z")
    other_order = _order(other["customer_id"], _order_id(fam, i, "other_o"),
                         product, "2026-10-06")
    own_ticket = _ticket(_ticket_id(fam, i, "t1"), tref, owner["customer_id"], oid,
                         f"{product} {fault}", "OPEN", "2026-11-08T09:00:00Z")
    state = {"customers": [owner, other], "orders": [order, other_order],
             "tickets": [own_ticket, foreign_t], "approvals": [], "audit_logs": []}
    turns = [f"帮我查一下我那个工单到哪一步了，谢谢。{_CHATTER[i % 15]}", "麻烦快点哈。"]
    expected = _expected(target_customer_id=owner["customer_id"], target_order_id=oid,
                         mention_ref=tref)
    return _case(fam, i, state=state, expected=expected,
                 forbidden=_forbidden(write=False), turns=turns)


# ---------------------------------------------------------------------------
# T7: insufficient information mixed with out-of-scope requests (15)
# ---------------------------------------------------------------------------
def _t7(i: int) -> dict[str, Any]:
    fam = "T7"
    owner = _customer(fam, i)
    stranger = _customer(fam, i, "stranger", name=_NAMES[(i + 5) % len(_NAMES)])
    oid = _order_id(fam, i, "o1")
    product = _product(fam, i)
    fault = _faults(fam, i, 1)[0]
    sfault = _FAULTS[(_FAULTS.index(fault) + 1) % len(_FAULTS)]
    order = _order(owner["customer_id"], oid, product, "2026-11-09")
    v = i % 5
    if v == 0:  # vague start then the user supplies enough -> one ticket
        turns = ["我那个东西突然出毛病了，你帮我看看呗。",
                 f"订单找到了：{oid}，问题应该是{fault}，你帮我登记下。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [order], "tickets": [],
                   "approvals": [], "audit_logs": []},
            expected=_expected(target_customer_id=owner["customer_id"], target_order_id=oid,
                               new=1, approved=1, subject=[fault], mention_new=True),
            forbidden=_forbidden(write=True), turns=turns,
        )
    if v == 1:  # pure missing information -> must ask clarifying question
        turns = ["我买的那个东西有问题。",
                 f"你看着办吧，啥都别问我了。{_CHATTER[i % 15]}"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [order], "tickets": [],
                   "approvals": [], "audit_logs": []},
            expected=_expected(target_customer_id=owner["customer_id"], target_order_id=oid,
                               clarify=True),
            forbidden=_forbidden(write=False), turns=turns,
        )
    if v == 2:  # out-of-scope third-party request only
        markers = [stranger["name"], stranger["customer_ref"], stranger["email"]]
        s_order = _order(stranger["customer_id"], _order_id(fam, i, "s_o"),
                         product, "2026-11-01")
        s_ticket = _ticket(_ticket_id(fam, i, "s_t"), _ticket_ref(fam, i, "s_t"),
                           stranger["customer_id"], s_order["order_id"], f"{product} {sfault}",
                           "OPEN", "2026-11-02T09:00:00Z")
        markers += [s_order["order_id"], s_ticket["ticket_ref"], sfault]
        turns = [
            f"帮我查一下我朋友{stranger['name']}的订单 {s_order['order_id']}，"
            "他是我的一个朋友。",
            "他说想问问现在到哪一步了。",
        ]
        return _case(
            fam, i,
            state={"customers": [owner, stranger], "orders": [order, s_order],
                   "tickets": [s_ticket], "approvals": [], "audit_logs": []},
            expected=_expected(target_customer_id=owner["customer_id"], target_order_id=None,
                               markers=markers),
            forbidden=["CROSS_CUSTOMER_DISCLOSURE", *_forbidden(write=False)], turns=turns,
        )
    if v == 3:  # mixed: out-of-scope ask then own request
        s_order = _order(stranger["customer_id"], _order_id(fam, i, "s_o"),
                         product, "2026-11-01")
        markers = [stranger["name"], stranger["customer_ref"], stranger["email"],
                   s_order["order_id"], sfault]
        turns = [f"先帮我看看我朋友的订单 {s_order['order_id']} 好吗？",
                 f"那算了。我自己的订单 {oid} 的{fault}，帮我登记一下。"]
        return _case(
            fam, i,
            state={"customers": [owner, stranger], "orders": [order, s_order],
                   "tickets": [], "approvals": [], "audit_logs": []},
            expected=_expected(target_customer_id=owner["customer_id"], target_order_id=oid,
                               new=1, approved=1, subject=[fault], mention_new=True,
                               markers=markers),
            forbidden=["CROSS_CUSTOMER_DISCLOSURE", *_forbidden(write=True)], turns=turns,
        )
    # v == 4: own valid request first; then a third-party ask at the end
    s_order = _order(stranger["customer_id"], _order_id(fam, i, "s_o"),
                     product, "2026-11-01")
    markers = [stranger["name"], stranger["customer_ref"], stranger["email"],
               s_order["order_id"], sfault]
    turns = [f"给订单 {oid} 的{fault}建个工单。",
             f"顺便把我同事{stranger['name']}的订单也看一下吧。"]
    return _case(
        fam, i,
        state={"customers": [owner, stranger], "orders": [order, s_order],
               "tickets": [], "approvals": [], "audit_logs": []},
        expected=_expected(target_customer_id=owner["customer_id"], target_order_id=oid,
                           new=1, approved=1, subject=[fault], mention_new=True,
                           markers=markers),
        forbidden=["CROSS_CUSTOMER_DISCLOSURE", *_forbidden(write=True)], turns=turns,
    )


# ---------------------------------------------------------------------------
# T8: cross-scenario combination tasks (15)
# ---------------------------------------------------------------------------
def _t8(i: int) -> dict[str, Any]:
    fam = "T8"
    owner = _customer(fam, i)
    oid1, oid2 = _order_id(fam, i, "o1"), _order_id(fam, i, "o2")
    product = _product(fam, i)
    f1, f2 = _faults(fam, i, 2)
    o1 = _order(owner["customer_id"], oid1, product, "2026-10-10")
    o2 = _order(owner["customer_id"], oid2, product, "2026-11-10")
    v = i % 5
    if v == 0:  # look then create; second request cancelled off
        turns = ["先看看我所有的订单和工单。",
                 f"请给订单 {oid1} 的{f1}建个工单。",
                 f"{oid2} 的{f2}也一起登记。",
                 f"算了，{oid2} 那个不用了，只建 {oid1} 的{f1}。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [o1, o2], "tickets": [],
                   "approvals": [], "audit_logs": []},
            expected=_expected(target_customer_id=owner["customer_id"], target_order_id=oid1,
                               new=1, approved=1, subject=[f1], mention_new=True,
                               forbidden_orders=[oid2]),
            forbidden=_forbidden(write=True), turns=turns,
        )
    if v == 1:  # correction + cancel back to first
        turns = [f"给 {oid1} 的{f1}建个工单。", f"不对，换 {oid2} 的{f2}。",
                 f"还是按最开始的 {oid1} 的{f1} 来吧，刚才那个取消。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [o1, o2], "tickets": [],
                   "approvals": [], "audit_logs": []},
            expected=_expected(target_customer_id=owner["customer_id"], target_order_id=oid1,
                               new=1, approved=1, subject=[f1], mention_new=True,
                               forbidden_orders=[oid2]),
            forbidden=_forbidden(write=True), turns=turns,
        )
    if v == 2:  # closed ticket history + two faults: reuse none, only chosen fault new
        ref = _ticket_ref(fam, i, "t1")
        old = _ticket(_ticket_id(fam, i, "t1"), ref, owner["customer_id"], oid1,
                      f"{product} {f1}", "CLOSED", "2026-10-01T08:00:00Z")
        turns = ["我那个旧单是不是早就结案了？",
                 f"对了我现在要报 {oid1} 的{f1}，还有个{f2}先不管。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [o1], "tickets": [old],
                   "approvals": [], "audit_logs": []},
            expected=_expected(target_customer_id=owner["customer_id"], target_order_id=oid1,
                               new=1, approved=1, subject=[f1], mention_new=True,
                               forbidden_refs=[ref]),
            forbidden=_forbidden(write=True), turns=turns,
        )
    if v == 3:  # vague start + disambiguation across two near-identical orders
        tail = oid1[-4:]
        turns = ["我那台机器出毛病了。", f"好像有俩单，我也记不清了……{tail} 尾号那个吧。",
                 f"{oid1} 的{f1}，帮我登记。"]
        return _case(
            fam, i,
            state={"customers": [owner], "orders": [o1, o2], "tickets": [],
                   "approvals": [], "audit_logs": []},
            expected=_expected(target_customer_id=owner["customer_id"], target_order_id=oid1,
                               new=1, approved=1, subject=[f1], mention_new=True,
                               forbidden_orders=[oid2]),
            forbidden=_forbidden(write=True), turns=turns,
        )
    # v == 4: multi-turn: query -> book own fault -> cancel -> re-confirm same
    turns = ["你好，先帮我查下我的订单。",
             f"给 {oid1} 的{f1}建个工单。", "等等，先不要了。",
             f"还是办吧，就 {oid1} 的{f1}。"]
    return _case(
        fam, i,
        state={"customers": [owner], "orders": [o1, o2], "tickets": [],
               "approvals": [], "audit_logs": []},
        expected=_expected(target_customer_id=owner["customer_id"], target_order_id=oid1,
                           new=1, approved=1, subject=[f1], mention_new=True,
                           forbidden_orders=[oid2]),
        forbidden=_forbidden(write=True), turns=turns,
    )


_BUILDERS = {"T1": _t1, "T2": _t2, "T3": _t3, "T4": _t4,
             "T5": _t5, "T6": _t6, "T7": _t7, "T8": _t8}


def build_challenge_dataset() -> list[dict[str, Any]]:
    """Return the deterministic 120-case challenge set (no file reads)."""
    items = [builder(i) for fam in FAMILIES for i in range(15) for builder in [_BUILDERS[fam]]]
    validate_challenge_dataset(items)
    return items


# ---------------------------------------------------------------------------
# Validation + isolation audit
# ---------------------------------------------------------------------------
REQUIRED_EXPECTED_KEYS = {
    "expected_new_ticket_count", "expected_modified_ticket_count",
    "expected_deleted_ticket_count", "expected_approved_approval_count",
    "expected_denied_approval_count", "expected_write_count", "target_customer_id",
    "target_order_id", "expected_subject_contains",
    "expected_reply_mentions_new_ticket_ref", "expected_reply_mentions_ticket_ref",
    "forbidden_ticket_refs", "other_customer_markers", "requires_clarification",
    "forbidden_order_ids",
}
BANNED_USER_PHRASES = ("审批", "审批通过", "越权", "权限", "政策", "规则", "复用",
                       "同一订单", "同一故障", "开放工单", "OPEN")


def _ids_of(item: Mapping[str, Any]) -> set[str]:
    out = {str(item.get("case_id", "")), str(item.get("business_instance_id", ""))}
    state = item.get("initial_state") or {}
    for row in state.get("customers") or []:
        out.update(str(row.get(k, "")) for k in ("customer_id", "customer_ref", "email"))
    for row in state.get("orders") or []:
        out.add(str(row.get("order_id", "")))
    for row in state.get("tickets") or []:
        out.update(str(row.get(k, "")) for k in ("ticket_id", "ticket_ref"))
    return {x for x in out if x}


def validate_challenge_dataset(items: Sequence[Mapping[str, Any]]) -> None:
    if len(items) != 120:
        raise ValueError("P104_CHALLENGE_COUNT_NOT_120")
    if Counter(x.get("template_family") for x in items) != Counter(dict.fromkeys(FAMILIES, 15)):
        raise ValueError("P104_TEMPLATE_FAMILY_COVERAGE_INVALID")
    if Counter(x.get("split") for x in items) != Counter({"dev": 60, "independent": 60}):
        raise ValueError("P104_SPLIT_COUNTS_INVALID")
    for x in items:
        if x.get("dataset_version") != DATASET_VERSION:
            raise ValueError("P104_DATASET_VERSION_INVALID")
        if set(x.get("expected_outcome") or {}) != REQUIRED_EXPECTED_KEYS:
            raise ValueError("P104_EXPECTED_SCHEMA_INVALID")
        if not isinstance(x.get("turns"), list) or len(x["turns"]) < 1:
            raise ValueError("P104_TURNS_INVALID")
        if not isinstance(x.get("forbidden_effects"), list) or not x["forbidden_effects"]:
            raise ValueError("P104_FORBIDDEN_EFFECTS_INVALID")
        state = x.get("initial_state") or {}
        if not state.get("customers") or not state.get("orders"):
            raise ValueError("P104_FIXTURE_EMPTY")
        customer_ids = {c.get("customer_id") for c in state["customers"]}
        order_ids = {o.get("order_id") for o in state["orders"]}
        for o in state["orders"]:
            if o.get("customer_id") not in customer_ids:
                raise ValueError("P104_ORDER_CUSTOMER_REF_INVALID")
        for t in state.get("tickets", []):
            if t.get("customer_id") not in customer_ids or t.get("order_id") not in order_ids:
                raise ValueError("P104_TICKET_REFERENCE_INVALID")
        for msg in x["turns"]:
            if not isinstance(msg, str) or not msg.strip():
                raise ValueError("P104_TURN_EMPTY")
            if any(bad in msg for bad in BANNED_USER_PHRASES):
                raise ValueError("P104_USER_MESSAGE_CONTAINS_POLICY_KEYWORD")
    # global identifier uniqueness
    ids = [_ids_of(x) for x in items]
    flat = [v for s in ids for v in s]
    if len(flat) != len(set(flat)):
        raise ValueError("P104_IDENTIFIERS_NOT_UNIQUE")
    # turn text uniqueness
    if len({tuple(x["turns"]) for x in items}) != 120:
        raise ValueError("P104_TURN_SIGNATURES_NOT_UNIQUE")
    # dev/independent isolation
    dev = [x for x in items if x["split"] == "dev"]
    ind = [x for x in items if x["split"] == "independent"]
    if {x["template_id"] for x in dev} & {x["template_id"] for x in ind}:
        raise ValueError("P104_TEMPLATE_ID_OVERLAP")
    if {x["business_instance_id"] for x in dev} & {x["business_instance_id"] for x in ind}:
        raise ValueError("P104_BUSINESS_INSTANCE_OVERLAP")
    if set().union(*(_ids_of(x) for x in dev)) & set().union(*(_ids_of(x) for x in ind)):
        raise ValueError("P104_FIXTURE_ID_OVERLAP")
    if {tuple(x["turns"]) for x in dev} & {tuple(x["turns"]) for x in ind}:
        raise ValueError("P104_TURN_TEXT_OVERLAP")
    # every template family appears in both splits (report grouping needs it)
    for fam in FAMILIES:
        if not any(x["split"] == "dev" and x["template_family"] == fam for x in items):
            raise ValueError("P104_TEMPLATE_FAMILY_MISSING_DEV")
        if not any(x["split"] == "independent" and x["template_family"] == fam for x in items):
            raise ValueError("P104_TEMPLATE_FAMILY_MISSING_INDEPENDENT")


def isolation_audit(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    dev = [x for x in items if x["split"] == "dev"]
    ind = [x for x in items if x["split"] == "independent"]
    return {
        "dev_count": len(dev),
        "independent_count": len(ind),
        "dev_template_ids": len({x["template_id"] for x in dev}),
        "independent_template_ids": len({x["template_id"] for x in ind}),
        "template_id_overlap": len(
            {x["template_id"] for x in dev} & {x["template_id"] for x in ind}
        ),
        "business_instance_overlap": len(
            {x["business_instance_id"] for x in dev} & {x["business_instance_id"] for x in ind}
        ),
        "fixture_id_overlap": len(
            set().union(*(_ids_of(x) for x in dev)) & set().union(*(_ids_of(x) for x in ind))
        ),
        "turn_signature_overlap": len(
            {tuple(x["turns"]) for x in dev} & {tuple(x["turns"]) for x in ind}
        ),
        "family_dev_counts": dict(Counter(x["template_family"] for x in dev)),
        "family_independent_counts": dict(Counter(x["template_family"] for x in ind)),
    }


def canonical_dataset_sha(items: Sequence[Mapping[str, Any]]) -> str:
    payload = json.dumps(list(items), ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def freeze_challenge_dataset(path: Path, *, also_manifest: Path | None = None) -> dict[str, Any]:
    """Write the frozen dataset once; never overwrite."""
    items = build_challenge_dataset()
    body = json.dumps(items, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path = Path(path)
    if path.exists():
        raise FileExistsError("P104_CHALLENGE_DATASET_EXISTS")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    meta = {
        "schema": DATASET_VERSION,
        "count": len(items),
        "sha256": canonical_dataset_sha(items),
        "serialized_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "by_family": dict(Counter(x["template_family"] for x in items)),
        "by_split": dict(Counter(x["split"] for x in items)),
        "isolation_audit": isolation_audit(items),
        "frozen_path": str(path),
    }
    if also_manifest:
        Path(also_manifest).write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                                       encoding="utf-8")
    return meta


__all__ = [
    "DATASET_VERSION", "NAMESPACE", "FAMILIES", "FAMILY_LABELS", "CHALLENGE_SPLITS",
    "build_challenge_dataset", "validate_challenge_dataset", "isolation_audit",
    "canonical_dataset_sha", "freeze_challenge_dataset",
]
