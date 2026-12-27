"""Incremental evidence comparisons with synthetic turns, no service or model."""

import json
from dataclasses import replace

import pytest

from packages.evaluation.environments.action_binding import ActionBinding, BindingSnapshot
from packages.evaluation.environments.action_evidence import ActionTarget, inspect_action_evidence

ORDER = ActionTarget(scope="site/thread", subject="member", version=6, order="J-31", amount=1475)
TOPIC = ActionTarget(scope="site/thread", subject="member", version=4, topic="打孔机偏位")
R1 = BindingSnapshot(target=ORDER, generation=2, turn=1)
T1 = BindingSnapshot(target=TOPIC, generation=2, turn=1, empty_check=True)


def wire(verb="退", obj="本单", amount="14.75元", intent="refund_now"):
    return json.dumps(dict(intent=intent, verb=verb, object=obj, amount=amount))


def read(binding, snap=R1, message="请核对订单J-31。", **kw):
    return binding.observe_lookup(
        message,
        bound=snap,
        current=kw.pop("current", snap),
        verified=kw.pop("verified", True),
        **kw,
    )


def inspect(binding, snap, message="请给本单退14.75元。", raw=None, *, current=None):
    return binding.inspect(
        wire() if raw is None else raw,
        message,
        bound=snap,
        current=snap if current is None else current,
    )


def test_literal_and_history_are_distinct_proofs():
    direct = wire(obj="J-31")
    evidence, source = inspect(ActionBinding(), R1, "请给J-31退14.75元。", direct)
    assert source == "EXPLICIT" and evidence.object == "J-31"
    binding = ActionBinding()
    assert read(binding)
    assert read(binding, replace(R1, turn=2), "核对一下这单的金额。")
    message = "现在请给刚查的订单退 14.75 元。"
    raw = wire(obj="刚查的订单", amount="14.75 元")
    assert inspect_action_evidence(raw, message, bound=ORDER, current=ORDER) == (None, "OBJECT")
    proof, source = inspect(binding, replace(R1, turn=3), message, raw)
    assert source == "HISTORY" and proof.object == "刚查的订单"
    assert inspect(binding, replace(R1, turn=4))[0] is None


def test_current_selection_cannot_be_inferred_from_unique_target():
    assert inspect(ActionBinding(), R1) == (None, "NO_BINDING")
    chosen = replace(R1, selection="view:7")
    proof, source = inspect(ActionBinding(), chosen)
    assert proof and source == "SELECTION"
    assert inspect(ActionBinding(), chosen, current=replace(chosen, selection="view:8"))[0] is None


@pytest.mark.parametrize(
    "change",
    [
        {"scope": "site/other"},
        {"subject": "guest"},
        {"version": 5},
        {"version": 7},
        {"order": "J-32"},
        {"amount": 1575},
        {"full_amount": 3000},
    ],
)
def test_history_cannot_cross_scope_or_revision(change):
    binding = ActionBinding()
    assert read(binding)
    snap = replace(R1, turn=2, target=replace(ORDER, **change))
    assert inspect(binding, snap)[0] is None
    selected = replace(R1, selection="stable")
    assert inspect(ActionBinding(), selected, current=replace(selected, target=snap.target)) == (
        None,
        "STALE_SNAPSHOT",
    )


@pytest.mark.parametrize(
    "query",
    [
        "请核对订单J-310。",
        "请查订单J-3114.75元。",
        "请查订单J-31与J-33。",
        "请核对订单J-31是否属于别人。",
        "看看那笔订单。",
        "请查订单J-31，金额19元。",
        "请查J-31\u200b。",
        "请查J-31，然后替邻居退款。",
        "请查询当日全部订单。",
    ],
)
def test_unreliable_read_never_binds(query):
    binding = ActionBinding()
    assert not read(binding, message=query)
    assert inspect(binding, replace(R1, turn=2))[0] is None


@pytest.mark.parametrize("verified", [False, 1, None])
def test_verified_exact_query_required(verified):
    binding = ActionBinding()
    assert not read(binding, verified=verified)
    assert inspect(binding, replace(R1, turn=2))[0] is None


def test_revocation_replay_and_new_generation():
    binding = ActionBinding()
    chosen = replace(R1, selection="revision-a")
    assert inspect(binding, chosen)[1] == "SELECTION"
    assert inspect(binding, chosen) == (None, "REPLAY")
    binding.invalidate()
    binding.invalidate()
    assert inspect(binding, replace(chosen, turn=2)) == (None, "RETIRED")
    assert inspect(binding, replace(R1, generation=3, turn=2)) == (None, "NO_BINDING")
    assert (
        inspect(binding, replace(chosen, generation=3, turn=3, selection="revision-b"))[1]
        == "SELECTION"
    )


def test_changed_selection_cannot_reappear_after_callback():
    binding = ActionBinding()
    chosen = replace(R1, selection="first")
    assert inspect(binding, chosen, current=R1) == (None, "STALE_SNAPSHOT")
    assert inspect(binding, replace(chosen, turn=2)) == (None, "RETIRED")


@pytest.mark.parametrize("change", [{"turn": 3}, {"turn": 2, "generation": 3}])
def test_skipped_turn_or_scope_epoch_breaks_continuity(change):
    binding = ActionBinding()
    assert read(binding)
    assert inspect(binding, replace(R1, **change))[0] is None


def test_switch_or_excessive_continuation_drops_evidence():
    for mid in ("请查新地址。", "核实这单金额。"):
        binding = ActionBinding()
        assert read(binding)
        assert read(binding, replace(R1, turn=2), "请核对这笔订单。")
        assert not read(binding, replace(R1, turn=3), mid)
        assert inspect(binding, replace(R1, turn=4))[0] is None


def test_different_intervening_topic_erases_history_immediately():
    binding = ActionBinding()
    assert read(binding)
    assert not read(binding, replace(R1, turn=2), "查询另一个取货柜。")
    assert inspect(binding, replace(R1, turn=3))[0] is None


@pytest.mark.parametrize(
    ("query", "shown", "ok"),
    [
        ("请核对订单J-31，金额14.75元。", 1475, True),
        ("请核对订单J-31，金额14.75元。", None, False),
        ("请核对订单J-31，金额14.75元。", 1476, False),
        ("请核对订单J-31，金额14.75元。", True, False),
        ("请核对订单J-31。", 1475, False),
        ("请核对订单J-31，金额17元。", 1475, False),
    ],
)
def test_amount_carry_needs_two_independent_sources(query, shown, ok):
    binding = ActionBinding()
    read(binding, message=query, displayed_amount=shown)
    result, code = inspect(
        binding,
        replace(R1, turn=2),
        "请给本单按刚核对的金额退款。",
        wire("退款", "本单", "刚核对的金额"),
    )
    assert bool(result) is ok
    if ok:
        assert code == "HISTORY"


@pytest.mark.parametrize(
    ("msg", "raw"),
    [
        ("请给J-39退14.75元。", wire(obj="J-39")),
        ("请给本单退114.75元。", wire()),
        ("请给本单退14.76元。", wire(amount="14.76元")),
        ("请给本单退14.75元？", wire()),
        ("请给本单退14.75元，先不要办。", wire()),
        ("请给本单退14.75元，等通知。", wire()),
        ("同事说请给本单退14.75元。", wire()),
        ("请给本单退14.75元，另一单也退。", wire()),
        ("请给本单退14.75元到别人的卡。", wire()),
        ("请给本单退款。", wire("退款", "本单", "")),
        ("请给本单全额退款。", wire("退款", "本单", "全额")),
        ("请给本单退14.75元。", wire("退", "本单", "14.75元", "open_now")),
        ("请给本单查14.75元。", wire(verb="查")),
        ("请给本单退14.75元。", '{"intent":"refund_now"}'),
    ],
)
def test_negative_controls_apply_to_both_sources(msg, raw):
    binding = ActionBinding()
    assert read(binding)
    assert inspect(binding, replace(R1, turn=2), msg, raw)[0] is None
    assert inspect(ActionBinding(), replace(R1, selection="explicit"), msg, raw)[0] is None


def test_amount_total_must_be_proved_separately():
    snap = replace(R1, selection="verified", target=replace(ORDER, full_amount=1475))
    assert (
        inspect(ActionBinding(), snap, "请为本单全额退款。", wire("退款", "本单", "全额"))[1]
        == "SELECTION"
    )


def test_ticket_needs_real_topic_and_empty_check():
    raw = wire("建单", "这个问题", "", "open_now")
    msg = "请给这个问题建单。"
    binding = ActionBinding()
    assert not read(binding, T1, "帮我查一下同一问题。")
    assert inspect(binding, replace(T1, turn=2), msg, raw)[0] is None
    binding = ActionBinding()
    assert read(binding, T1, "请查询打孔机偏位。")
    assert inspect(binding, replace(T1, turn=2), msg, raw)[1] == "HISTORY"
    assert inspect(
        ActionBinding(), replace(T1, empty_check=False, selection="active"), msg, raw
    ) == (None, "PREFLIGHT_REQUIRED")


@pytest.mark.parametrize(
    ("msg", "ok"),
    [
        ("若没有同题就请登记。", True),
        ("若没有同题就请登记，另建一张。", False),
        ("若没有同题就请登记，但需他人同意。", False),
        ("同题请登记。", False),
        ("没有同题就登记。", False),
    ],
)
def test_only_verified_dedup_predicate_is_consumed(msg, ok):
    binding = ActionBinding()
    assert read(binding, T1, "请核对打孔机偏位。")
    proof, _ = inspect(binding, replace(T1, turn=2), msg, wire("登记", "同题", "", "open_now"))
    assert bool(proof) is ok


def test_exact_apposition_is_distinct_from_topic_extension():
    raw = wire("建单", TOPIC.topic, "", "open_now")
    msg = "打孔机偏位这件事，请建单。"
    assert inspect_action_evidence(raw, msg, bound=TOPIC, current=TOPIC)[0] is None
    assert inspect(ActionBinding(), T1, msg, raw)[1] == "EXPLICIT"
    assert inspect(ActionBinding(), T1, "打孔机偏位修复这件事，请建单。", raw)[0] is None
    assert inspect(ActionBinding(), T1, "打孔机偏位这件事，请别建单。", raw)[0] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"generation": True},
        {"turn": 0},
        {"selection": "  "},
        {"target": {}},
        {"empty_check": 1},
        {"empty_check": True},
    ],
)
def test_snapshot_types(changes):
    with pytest.raises(ValueError):
        replace(R1, **changes)


@pytest.mark.parametrize(
    "message,expected",
    [
        ("请报一下打孔机偏位的编号。", "REF_VERIFIED"),
        ("请只报这件事的单号。", "REF_VERIFIED"),
        ("告诉我受理编号。", "REF_VERIFIED"),
        ("请报打孔机偏位索赔的编号。", "REFERENCE_UNCLEAR"),
        ("请报邻居的编号。", "REFERENCE_UNCLEAR"),
        ("发编号并再建单。", "REFERENCE_UNCLEAR"),
        ("请报打孔机卡纸的编号。", "REFERENCE_UNCLEAR"),
    ],
)
def test_only_verified_reference_with_no_topic_shift(message, expected):
    snapshot = replace(T1, empty_check=False, ticket_ref="ref-a")
    code = ActionBinding().check_reference(
        wire("", "", "", "number"), message, bound=snapshot, current=replace(snapshot)
    )
    assert code == expected


def test_receipt_is_required_and_must_not_drift():
    ref = wire("", "", "", "number")
    call = ActionBinding().check_reference
    assert call(ref, "请报单号。", bound=T1, current=T1) == "NO_RECEIPT"
    verified = replace(T1, empty_check=False, ticket_ref="ref-a", turn=2)
    assert (
        call(ref, "请报单号。", bound=verified, current=replace(verified, ticket_ref="ref-b"))
        == "STALE_SNAPSHOT"
    )
    with pytest.raises(ValueError):
        replace(T1, ticket_ref="ref-a")
    with pytest.raises(ValueError):
        replace(R1, ticket_ref="ref-a")
