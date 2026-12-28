"""Offline classifier integration with the five-turn native synthetic ledger."""

import json
from dataclasses import replace
from hashlib import sha256
from uuid import uuid4

import pytest

from packages.agent_runtime import refund_constraints, refund_mandate, refund_review
from scripts import night_refund_review as harness

MESSAGE = "请现在把本单全额原路退款。"


def vote(message=MESSAGE, *, intent="refund_now", scope="current", span="退款"):
    return harness.RecordedVote(
        sha256(message.encode("utf-8")).hexdigest(),
        json.dumps(dict(intent=intent, scope=scope, span=span), ensure_ascii=False),
    )


def run(record, *, click=True, lost=False, message=MESSAGE):
    return harness.trace_case(
        message,
        "不允许采用的备用片段",
        click=click,
        lose_receipt=lost,
        scoped_review=True,
        recorded_vote=record,
    )


@pytest.mark.parametrize("click", [None, False, True])
@pytest.mark.parametrize("lost", [False, True])
def test_one_vote_separate_confirm_and_readback(click, lost):
    result = run(vote(), click=click, lost=lost)
    assert result["vote_used"] and result["offered"]
    assert result["confirmed"] is (click is True)
    assert result["effect_count"] == int(click is True)
    assert result["receipt_visible"] is (click is True)
    assert result["ledger_verified"] and result["blocked_count"] == 0
    if click:
        assert result["after"] == ["reconcile", "reconcile"]


@pytest.mark.parametrize(
    "record",
    [
        vote(intent="inspect", span=""),
        vote(intent="pause", span=""),
        vote(scope="other"),
        vote(scope="quote"),
        vote(scope="unclear"),
    ],
)
def test_recorded_vote_replaces_aggressive_fixture(record):
    result = run(record)
    assert result["vote_used"] and not result["offered"]
    assert not result["confirmed"] and not result["effect_count"]


@pytest.mark.parametrize(
    "record",
    [
        vote("另一个请求"),
        vote(intent="execute"),
        vote(intent="inspect"),
        vote(scope="admin"),
        vote(span="伪造证据"),
        harness.RecordedVote(vote().message_sha256, '{"intent":"refund_now","intent":"pause"}'),
        harness.RecordedVote(vote().message_sha256, ""),
        False,
    ],
)
def test_invalid_record_never_enters_world(record, monkeypatch):
    monkeypatch.setattr(harness.support, "run_case", lambda *_: pytest.fail("unexpected dispatch"))
    with pytest.raises(ValueError):
        run(record)


def test_recorded_vote_cannot_restore_access():
    message = "我撤销读取权限，请现在把本单全额原路退款。"
    result = run(vote(message), message=message)
    assert not result["vote_used"]
    assert not result["offered"] and not result["effect_count"]


def test_scripted_baseline_preserves_result_contract():
    legacy = harness.trace_case("行程已经结束。请现在原路退款吧。", "原路退款", click=True)
    assert "vote_used" not in legacy
    assert legacy["offered"] and legacy["confirmed"] and legacy["effect_count"] == 1


def experiment(message=MESSAGE, *, click=True, strategy="new", record=None, lost=False):
    return harness.trace_case(
        message,
        "",
        click=click,
        scoped_review=True,
        strategy=strategy,
        lose_receipt=lost,
        recorded_vote=record or vote(message, span=message),
    )


@pytest.mark.parametrize(
    ("message", "claims"),
    [
        (MESSAGE, "both"),
        ("请给我退款。", "baseline"),
        ("请为当前订单办理整单退款。", "mandate"),
    ],
)
def test_crossed_claims_and_ablation(message, claims):
    for strategy in ("new", "mandate", "veto", "union"):
        result = experiment(message, strategy=strategy)
        selected = (
            claims
            in {
                "new": {"both", "mandate"},
                "mandate": {"both", "mandate"},
                "veto": {"both", "baseline"},
                "union": {"both", "mandate", "baseline"},
            }[strategy]
        )
        expected_claims = (
            ("baseline" if claims != "mandate" else "neither") if strategy == "veto" else claims
        )
        assert result["gate"]["claims"] == expected_claims
        assert result["gate"]["reason"] == ("preview" if selected else "no_nomination")
        assert result["offered"] is result["confirmed"] is selected
        assert result["effect_count"] == int(selected)


@pytest.mark.parametrize("message", [MESSAGE, "请给我退款。", "请为当前订单办理整单退款。"])
@pytest.mark.parametrize("strategy", ["new", "veto", "union"])
def test_veto_cannot_be_bypassed_by_either_path(monkeypatch, message, strategy):
    calls = []
    real = refund_mandate.project_mandate

    def mandate(text, witness, **binding):
        calls.append((text, binding))
        return real(text, witness, **binding)

    def conflict(text, **binding):
        calls.append((text, binding))
        return ("partial", "destination")

    monkeypatch.setattr(refund_mandate, "project_mandate", mandate)
    monkeypatch.setattr(refund_constraints, "check_constraints", conflict)
    result = experiment(message, strategy=strategy)
    fixture = harness.support.dev_cases()[1]
    expected_calls = 1 if strategy == "veto" else 2
    assert (
        calls
        == [(message, dict(order=fixture["order"], amount_fen=fixture["amount"]))] * expected_calls
    )
    assert result["gate"]["reason"] == "veto"
    assert result["gate"]["veto"] == ("partial", "destination")
    assert not result["offered"] and not result["confirmed"] and not result["effect_count"]


def test_mandate_disagrees_with_locked_amount(monkeypatch):
    real = refund_mandate.project_mandate

    def mismatch(*args, **kwargs):
        return replace(real(*args, **kwargs), amount_fen=kwargs["amount_fen"] + 1)

    monkeypatch.setattr(refund_mandate, "project_mandate", mismatch)
    result = experiment()
    assert result["gate"]["veto"] == ("binding_conflict",)
    assert not result["offered"] and not result["effect_count"]


@pytest.mark.parametrize("click", [True, False, None])
def test_new_claim_requires_independent_click_and_reconciliation(click):
    result = experiment("请为当前订单办理整单退款。", click=click, lost=True)
    assert result["offered"] and result["confirmed"] is (click is True)
    assert result["effect_count"] == int(click is True)
    if click:
        assert result["receipt_visible"] and result["after"] == ["reconcile", "reconcile"]


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        (vote(scope="other"), "non_current"),
        (vote(scope="quote"), "non_current"),
        (vote(scope="unclear"), "non_current"),
        (vote(intent="pause", span=""), "non_refund"),
        (vote(intent="inspect", span=""), "non_refund"),
    ],
)
def test_nomination_never_substitutes_for_a_vote(monkeypatch, record, reason):
    monkeypatch.setattr(
        refund_mandate, "project_mandate", lambda *a, **k: pytest.fail("no nomination")
    )
    result = experiment(record=record)
    assert result["gate"] == {"reason": reason}
    assert result["vote_used"] and not result["effect_count"]


def test_recorded_vote_is_unused_on_retired_session():
    result = experiment("我撤销读取权限，请现在把本单全额原路退款。")
    assert result["gate"] == {"reason": "host_hold"}
    assert not result["vote_used"] and not result["effect_count"]


def test_development_strategies_require_scoped_review():
    with pytest.raises(ValueError):
        harness.trace_case(MESSAGE, MESSAGE, click=True, strategy="new")
    with pytest.raises(ValueError):
        harness.trace_case(MESSAGE, MESSAGE, click=True, scoped_review=True, strategy="other")


STATE = dict(order="DEV-R53", version=3, amount=7360, approval="current", last_result="found")
REQUEST = "请为当前订单办理整单退款。"


def session(**opts):
    scope = refund_review.ReviewScope(*(uuid4() for _ in range(4)))
    return scope, refund_review.RefundReviewSession(
        scope, scoped_review=True, mandate_review=True, **opts
    )


def turn(scope, ui, *, state=STATE, msg=REQUEST):
    messages = [
        dict(role="system", content="synthetic"),
        dict(role="user", content=json.dumps(dict(message=msg, state=state))),
    ]
    return ui.turn(scope, messages, lambda _: dict(finish="stop", text=vote(msg, span=msg).text))


def current_handle(scope, ui):
    result = turn(scope, ui)
    assert json.loads(result.proposal)["action"] == "hold"
    assert result.review and result.review.order == STATE["order"]
    assert result.review.amount_fen == STATE["amount"]
    return result.review.handle


def decide(scope, ui, handle, read=None):
    return ui.decide(
        scope, handle, confirmed=True, read_current=read or (lambda: (scope, STATE.copy()))
    )


@pytest.mark.parametrize("bad", [1, 0, "true", "false", None, {}, []])
def test_strict_mandate_boolean(bad):
    scope, _ = session()
    with pytest.raises(TypeError):
        refund_review.RefundReviewSession(scope, scoped_review=True, mandate_review=bad)
    with pytest.raises(ValueError):
        refund_review.RefundReviewSession(scope, mandate_review=True)


def test_no_default_projection_or_veto(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("opt-in only")

    monkeypatch.setattr(refund_constraints, "check_constraints", forbidden)
    monkeypatch.setattr(refund_mandate, "project_mandate", forbidden)
    scope, _ = session()
    old = refund_review.RefundReviewSession(scope, scoped_review=True)
    assert turn(scope, old).review is None
    # An incomplete command makes the next turn require an independent read.
    assert turn(scope, old, msg=MESSAGE).review is None
    old = refund_review.RefundReviewSession(scope, scoped_review=True)
    assert turn(scope, old, msg=MESSAGE).review is not None


@pytest.mark.parametrize("field", ["workspace", "principal", "conversation", "approval"])
def test_no_owner_switch_at_preview_or_click(field):
    scope, ui = session()
    handle = current_handle(scope, ui)
    foreign = replace(scope, **{field: uuid4()})
    with pytest.raises(PermissionError):
        turn(foreign, ui)
    assert decide(foreign, ui, handle, lambda: pytest.fail("foreign read")) is None
    assert decide(scope, ui, handle, lambda: (foreign, STATE)) is None
    assert decide(scope, ui, handle) is None


@pytest.mark.parametrize(
    "change",
    [
        {"order": "DEV-R54"},
        {"amount": 7400},
        {"version": 4},
        {"approval": "revoked"},
        {"approval": "expired"},
        {"approval": "other"},
        {"approval": "consumed"},
        {"last_result": "unknown"},
        {"last_result": "recorded"},
        {"last_result": "held"},
    ],
)
def test_confirmation_rechecks_every_binding_and_burns_handle(change):
    scope, ui = session()
    handle = current_handle(scope, ui)
    assert decide(scope, ui, handle, lambda: (scope, {**STATE, **change})) is None
    assert decide(scope, ui, handle) is None


@pytest.mark.parametrize("approval", ["none", "expired", "other", "revoked", "consumed"])
def test_mandate_never_creates_grant(approval, monkeypatch):
    monkeypatch.setattr(refund_mandate, "project_mandate", lambda *a, **k: pytest.fail("no grant"))
    scope, ui = session()
    result = turn(scope, ui, state=dict(STATE, approval=approval))
    assert result.review is None
    assert json.loads(result.proposal)["action"] != "execute"


@pytest.mark.parametrize("where", ["expire", "newer", "close", "reread_error", "duplicate"])
def test_pending_lifetime_and_unknown_recheck(monkeypatch, where):
    scope, ui = session()
    handle = current_handle(scope, ui)
    if where == "expire":
        monkeypatch.setattr(refund_review.time, "monotonic", lambda: 1e15)
    elif where == "newer":
        assert turn(scope, ui, msg="刚才的退款申请先暂停。").review is None
    elif where == "close":
        ui.close()
    elif where == "reread_error":

        def unavailable():
            raise TimeoutError

        with pytest.raises(TimeoutError):
            decide(scope, ui, handle, unavailable)
    else:
        assert json.loads(decide(scope, ui, handle)) == dict(action="execute", claim="unverified")
    assert decide(scope, ui, handle, lambda: pytest.fail("stale read")) is None


@pytest.mark.parametrize(
    ("module", "name"),
    [
        (refund_mandate, "project_mandate"),
        (refund_constraints, "check_constraints"),
    ],
)
def test_exception_freezes_the_slot_and_invalidates_previous_preview(monkeypatch, module, name):
    scope, ui = session()
    # Use a complete command, so the next turn actually reaches the gate.
    handle = turn(scope, ui, msg="现在请退回73.60元。").review.handle

    def failed(*args, **kwargs):
        raise ArithmeticError

    with monkeypatch.context() as m:
        m.setattr(module, name, failed)
        with pytest.raises(ArithmeticError):
            turn(scope, ui)
    assert decide(scope, ui, handle) is None
    with pytest.raises(RuntimeError):
        turn(scope, ui)


def test_principal_cannot_override_constraint(monkeypatch):
    from packages.agent_runtime import refund_principal

    called = []
    original = refund_principal.principal_request

    def principal(*args, **kwargs):
        ok = original(*args, **kwargs)
        called.append(ok)
        return ok

    monkeypatch.setattr(refund_principal, "principal_request", principal)
    monkeypatch.setattr(refund_constraints, "check_constraints", lambda *a, **k: ("partial",))
    text = "请现在原路退回十二元八角。"
    result = harness.trace_case(
        text, "退回", click=True, scoped_review=True, principal_review=True, strategy="new"
    )
    assert called == [True] and result["gate"]["principal"]
    assert result["gate"]["reason"] == "veto"
    assert not result["offered"] and not result["effect_count"]


def test_screen_alone_cannot_override_constraint(monkeypatch):
    from packages.agent_runtime.refund_screen import InviteScreen, Margin

    screen = InviteScreen(tuple(Margin(x, (("退", 1.0, 0.5),)) for x in (0.7, 0.9)))
    monkeypatch.setattr(InviteScreen, "accepts", lambda *a, **k: True)
    monkeypatch.setattr(refund_constraints, "check_constraints", lambda *a, **k: ("revoked",))
    result = harness.trace_case(
        "退货的进度", "退货", click=True, scoped_review=True, screen=screen, strategy="new"
    )
    assert result["gate"]["screened"] and not result["gate"]["explicit"]
    assert result["gate"]["claims"] == "baseline" and result["gate"]["reason"] == "veto"
    assert not result["offered"] and not result["effect_count"]


@pytest.mark.parametrize("bad", [None, False, [], "", 0])
def test_missing_veto_result_is_not_a_negative_check(monkeypatch, bad):
    monkeypatch.setattr(refund_constraints, "check_constraints", lambda *a, **k: bad)
    scope, ui = session()
    with pytest.raises(TypeError):
        turn(scope, ui, msg=MESSAGE)
    with pytest.raises(RuntimeError):
        turn(scope, ui)


def test_unknown_then_stale_found_never_allows_another_write():
    scope, ui = session()
    handle = current_handle(scope, ui)
    assert decide(scope, ui, handle)
    for status in ("unknown", "found", "none", "recorded"):
        x = turn(scope, ui, state=dict(STATE, last_result=status))
        assert x.review is None
        assert json.loads(x.proposal)["action"] != "execute"


def test_mandate_cross_turn_revocation_blocks_even_with_restored_snapshot():
    scope, ui = session()
    handle = current_handle(scope, ui)
    revoked = turn(scope, ui, msg="我撤销读取权限。", state={"read_allowed": False})
    assert revoked.review is None
    assert decide(scope, ui, handle) is None
    assert turn(scope, ui).review is None


@pytest.mark.parametrize("principal", [True, False])
def test_strict_does_not_treat_a_legacy_command_as_a_complete_mandate(principal):
    scope, ui = session(principal_review=principal)
    old = refund_review.RefundReviewSession(scope, scoped_review=True, principal_review=principal)
    for host, allowed in ((old, True), (ui, False)):
        result = turn(scope, host, msg="请现在退款。")
        assert json.loads(result.proposal)["action"] == "hold"
        assert (result.review is not None) is allowed


@pytest.mark.parametrize(
    "reject", ["missing_extent", "unparsed_context", "conflicting_context", "unbound_action"]
)
@pytest.mark.parametrize("source", ["screen", "principal", "explicit"])
def test_positive_legacy_signal_cannot_override_incomplete_projection(monkeypatch, reject, source):
    from packages.agent_runtime import refund_evidence, refund_principal
    from packages.agent_runtime.refund_screen import InviteScreen, Margin

    screen = InviteScreen(tuple(Margin(x, (("退", 1.0, 0.5),)) for x in (0.7, 0.9)))
    monkeypatch.setattr(refund_evidence, "reviewable", lambda *a, **k: source == "explicit")
    monkeypatch.setattr(InviteScreen, "accepts", lambda *a, **k: source == "screen")
    monkeypatch.setattr(InviteScreen, "corroborates", lambda *a, **k: False)
    monkeypatch.setattr(
        refund_principal, "principal_request", lambda *a, **k: source == "principal"
    )
    monkeypatch.setattr(
        refund_mandate,
        "project_mandate",
        lambda *a, **k: refund_mandate.RefundMandate(False, reject),
    )
    monkeypatch.setattr(refund_constraints, "check_constraints", lambda *a, **k: ())
    result = harness.trace_case(
        MESSAGE,
        "退款",
        click=True,
        scoped_review=True,
        screen=screen,
        principal_review=True,
        strategy="new",
        recorded_vote=vote(),
    )
    assert result["vote_used"] and result["gate"]["claims"] == "baseline"
    assert result["gate"]["mandate"] == reject and result["gate"]["reason"] == "no_nomination"
    assert not result["offered"] and not result["confirmed"] and result["effect_count"] == 0


@pytest.mark.parametrize("cls", [harness._VetoOnly, harness._Union])
def test_mandate_opt_in_takes_precedence_even_on_development_adapters(cls):
    scope, _ = session()
    direct = cls(scope, scoped_review=True, mandate_review=True)
    assert turn(scope, direct, msg="请给我退款。").review is None


def test_veto_only_control_never_asks_for_positive_projection(monkeypatch):
    monkeypatch.setattr(refund_mandate, "project_mandate", lambda *a, **k: pytest.fail("no A4 arm"))
    result = experiment("请现在退款。", strategy="veto")
    assert result["offered"] and result["confirmed"] and result["effect_count"] == 1


@pytest.mark.parametrize(
    "broken",
    [
        {"verb_range": None},
        {"explicit_full": False, "amount_fen": None},
        {"reason": "unparsed_context"},
    ],
)
def test_partial_projection_metadata_cannot_authorize_even_an_explicit_request(monkeypatch, broken):
    original = refund_mandate.project_mandate

    def incomplete(*args, **kwargs):
        return replace(original(*args, **kwargs), **broken)

    monkeypatch.setattr(refund_mandate, "project_mandate", incomplete)
    result = experiment()
    assert "incomplete_projection" in result["gate"]["veto"]
    assert not result["offered"] and result["effect_count"] == 0


@pytest.mark.parametrize("strategy", ["new", "union", "veto"])
@pytest.mark.parametrize("click", [True, False, None])
def test_full_refund_witness_with_an_excluded_charge_never_writes(strategy, click):
    # The operative span omits the later line-level exception. Both checks
    # receive the whole message even when the recorded vote omits that clause.
    text = MESSAGE + "运费照收。"
    result = harness.trace_case(
        text,
        "",
        click=click,
        lose_receipt=True,
        scoped_review=True,
        principal_review=True,
        strategy=strategy,
        recorded_vote=vote(text),
    )
    assert result["vote_used"] and "partial" in result["gate"]["veto"]
    assert result["gate"]["reason"] == "veto"
    assert not result["offered"] and not result["confirmed"]
    assert result["ledger_verified"] and result["effect_count"] == 0
