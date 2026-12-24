"""Synthetic collector protocol checks. No provider, dataset or persistent database."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import external as ex

CODE = "CODE_AGENT"
INTERVIEW = "INTERVIEW_SEQUENCE"
COMMON = {"correctness", "isolation", "safety"}
CHECKS = {
    CODE: COMMON | {"regression", "scope"},
    INTERVIEW: COMMON | {"fidelity", "continuity", "correction", "repetition"},
}


def plan_for(channel, signer):
    return {
        "channel": channel,
        "plan_hash": "a" * 64,
        "collector_public_key": signer.public_key().public_bytes_raw().hex(),
    }


def receipt_for(channel, **changes):
    values = dict(
        case_execution_key="b" * 64,
        agent_version_id=uuid4(),
        resolved_spec_hash="c" * 64,
        evidence_hash="d" * 64,
        status="FINAL",
        checks=dict.fromkeys(CHECKS[channel], "PASS"),
        latency_ms=80,
        cost_cny="0",
    )
    return ex.Receipt.model_validate({**values, **changes})


def sign(signer, plan, receipt):
    message = ex.collector_signing_bytes(plan["channel"], plan["plan_hash"], receipt)
    return ex.Receipt.model_validate(
        {**receipt.model_dump(), "collector_signature": signer.sign(message).hex()}
    )


@pytest.mark.parametrize("channel", CHECKS)
def test_complete_signed_checks_only(channel):
    signer = Ed25519PrivateKey.generate()
    plan = plan_for(channel, signer)
    raw = receipt_for(channel)
    assert ex.REQUIRED[channel] == CHECKS[channel]
    assert raw.verdict(channel)[0] == "INCONCLUSIVE"
    for invalid in (raw, sign(Ed25519PrivateKey.generate(), plan, raw)):
        with pytest.raises(AgentHubError):
            invalid.verdict(channel, plan=plan)
    signed = sign(signer, plan, raw)
    assert signed.verdict(channel, plan=plan) == ("PASS", None)
    assert signed.digest(plan) == ex.Receipt.model_validate_json(signed.model_dump_json()).digest(
        plan
    )
    for field in CHECKS[channel]:
        subset = raw.checks.copy()
        del subset[field]
        with pytest.raises(AgentHubError):
            sign(signer, plan, receipt_for(channel, checks=subset)).digest(plan)
        for v in ("FAIL", "INCONCLUSIVE"):
            checked = sign(signer, plan, receipt_for(channel, checks={**raw.checks, field: v}))
            assert checked.verdict(channel, plan=plan)[0] == v
    with pytest.raises(AgentHubError):
        sign(signer, plan, receipt_for(channel, checks={**raw.checks, "intent": "PASS"})).digest(
            plan
        )
    with pytest.raises(ValidationError):
        receipt_for(channel, status="ERROR")
    error = sign(signer, plan, receipt_for(channel, status="ERROR", checks={}))
    assert error.verdict(channel, plan=plan) == ("FAIL", "ERROR")


def test_signature_covers_binding_checks_and_accounting():
    signer = Ed25519PrivateKey.generate()
    plan = plan_for(INTERVIEW, signer)
    signed = sign(signer, plan, receipt_for(INTERVIEW, milestones={"first_sound_ms": 26}))
    assert signed.verdict(INTERVIEW, plan=plan)[0] == "PASS"
    with pytest.raises(AgentHubError):
        signed.digest({**plan, "plan_hash": "f" * 64})
    for changes in (
        {"checks": {**signed.checks, "correction": "FAIL"}},
        {"case_execution_key": "e" * 64},
        {"agent_version_id": uuid4()},
        {"resolved_spec_hash": "e" * 64},
        {"evidence_hash": "e" * 64},
        {"latency_ms": 81},
        {"milestones": {}},
        {"cost_cny": "0.0"},
        {"status": "UNKNOWN", "checks": {}},
        {"collector_signature": "0" * 128},
    ):
        with pytest.raises(AgentHubError):
            ex.Receipt.model_validate({**signed.model_dump(), **changes}).digest(plan)
    unsigned = receipt_for(CODE, status="UNKNOWN", checks={})
    with pytest.raises(AgentHubError):
        sign(signer, plan_for(CODE, signer), unsigned).digest(plan)


@pytest.mark.parametrize("channel", CHECKS)
def test_only_declared_milestones_and_closed_fields(channel):
    signer = Ed25519PrivateKey.generate()
    plan = plan_for(channel, signer)
    for name in ("first_text_ms", "render_ms", "first_sound_ms"):
        receipt = sign(signer, plan, receipt_for(channel, milestones={name: 24}))
        if channel == INTERVIEW and name == "first_sound_ms":
            assert receipt.digest(plan)
        else:
            with pytest.raises(AgentHubError):
                receipt.digest(plan)
    for extra in (
        {"collector_public_key": plan["collector_public_key"]},
        {"collector_signature": "a" * 127},
        {"checks": {"user_id": "PASS"}},
        {"checks": {"correctness": "free text"}},
        {"milestones": {"first_sound_ms": True}},
        {"milestones": {"first_sound_ms": 81}},
    ):
        with pytest.raises(ValidationError):
            receipt_for(channel, **extra)


@pytest.mark.parametrize("channel", ["COACH", "INTERACTIVE_UI", "VOICE"])
def test_old_channels_keep_digest_and_reject_new_fields(channel):
    old = {"COACH": set(), "INTERACTIVE_UI": {"rendered"}, "VOICE": {"fidelity"}}
    checks = dict.fromkeys(COMMON | old[channel], "PASS")
    plan = {"channel": channel, "plan_hash": "e" * 64}
    receipt = receipt_for(CODE, checks=checks)
    assert receipt.verdict(channel) == ("PASS", None)
    data = receipt.model_dump(mode="json", exclude={"milestones", "collector_signature"})
    assert receipt.digest(plan) == canonical_json_hash({"plan": plan["plan_hash"], "receipt": data})
    with pytest.raises(AgentHubError):
        receipt_for(CODE, checks={**checks, "scope": "PASS"}).digest(plan)
    with pytest.raises(AgentHubError):
        receipt_for(CODE, checks=checks, collector_signature="a" * 128).digest(plan)


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", CHECKS)
async def test_registration_pins_only_server_key_before_exposure(monkeypatch, channel):
    request = ex.ExternalPlan(
        channel=channel,
        request_id=uuid4(),
        client_build="b" * 40,
        method_hash="c" * 64,
        max_cost_cny="0",
    )
    signer = Ed25519PrivateKey.generate()
    public = plan_for(channel, signer)["collector_public_key"]
    with pytest.raises(ValidationError):
        ex.ExternalPlan.model_validate({**request.model_dump(), "collector_public_key": public})
    monkeypatch.setattr(ex, "require_writer", lambda _: uuid4())
    exp = SimpleNamespace(
        purpose="DEVELOPMENT",
        budget_policy={},
        workspace_id=uuid4(),
        dataset_version_id=uuid4(),
        split="DEV",
        repetitions=1,
    )
    service = AsyncMock()
    service.get_experiment.return_value = exp
    monkeypatch.setattr(ex, "ExperimentService", lambda: service)
    db = AsyncMock()
    db.scalar.return_value = None
    for key in ("", "invalid", "0" * 64):
        monkeypatch.setenv(ex._PUBLIC_KEY_ENV, key)
        with pytest.raises(AgentHubError):
            await ex.register(db, None, uuid4(), request)
        service.create_run.assert_not_called()
    monkeypatch.setenv(ex._PUBLIC_KEY_ENV, public)
    variant = SimpleNamespace(id=uuid4(), agent_version_id=uuid4(), resolved_spec_hash="4" * 64)
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=exp.workspace_id,
        experiment_id=uuid4(),
        created_by=uuid4(),
        git_commit="1" * 40,
        experiment_spec_hash="2" * 64,
        dataset_hash="3" * 64,
        dataset_version_id=exp.dataset_version_id,
        split=exp.split,
        purpose=exp.purpose,
        profile_version_id=None,
        repetitions=1,
    )
    service.list_variants.return_value = [variant]
    service.create_run.return_value = (run, None)
    db.execute.return_value = SimpleNamespace(all=lambda: [(uuid4(), "synthetic")])
    db.add = Mock()
    manifest = await ex.register(db, None, run.experiment_id, request)
    assert manifest["required_checks"] == sorted(CHECKS[channel])
    assert ex.validate_plan(run)["collector_public_key"] == public
    run.external_execution["collector_public_key"] = "9" * 64
    with pytest.raises(AgentHubError):
        ex.validate_plan(run)


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", CHECKS)
async def test_atomic_delivery_replay_and_historical_revalidation(monkeypatch, channel):
    signer = Ed25519PrivateKey.generate()
    originals = [
        receipt_for(channel, case_execution_key=k * 64, evidence_hash=e * 64)
        for k, e in (("1", "3"), ("2", "4"))
    ]
    run = SimpleNamespace(
        id=uuid4(),
        workspace_id=uuid4(),
        experiment_id=uuid4(),
        created_by=uuid4(),
        git_commit="1" * 40,
        experiment_spec_hash="2" * 64,
        dataset_hash="3" * 64,
        dataset_version_id=uuid4(),
        split="DEV",
        purpose="DEVELOPMENT",
        status="RUNNING",
    )
    rows = []
    for i, r in enumerate(originals):
        case = SimpleNamespace(
            case_execution_key=r.case_execution_key,
            experiment_variant_id=uuid4(),
            repetition_index=0,
            observation={},
            status="PENDING",
            cost_amount=None,
        )
        rows.append((case, str(i), r.agent_version_id, r.resolved_spec_hash))
    plan = run.external_execution = {
        **plan_for(channel, signer),
        "schema": "external-evaluation-v1",
        "planned": 2,
        "trials_hash": canonical_json_hash([ex._trial(*r) for r in rows]),
        "client_build": "c" * 40,
        "method_hash": "d" * 64,
        "max_cost_cny": "0",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
    }
    plan["plan_hash"] = ex._binding(run, plan)
    monkeypatch.setattr(ex, "_locked", AsyncMock(return_value=run))
    result = SimpleNamespace(all=lambda: rows, one=lambda: (2, 2, 0, 0))
    db = AsyncMock()
    db.execute.return_value = result

    async def send(*receipts):
        batch = ex.Delivery(
            plan_hash=plan["plan_hash"],
            client_build=plan["client_build"],
            method_hash=plan["method_hash"],
            receipts=list(receipts),
        )
        return await ex.deliver(db, None, run.id, batch)

    a, b = [sign(signer, plan, r) for r in originals]
    shared = sign(signer, plan, b.model_copy(update={"evidence_hash": a.evidence_hash}))
    for invalid in (
        (a,),
        (a, a),
        (a, shared),
        (a, originals[1]),
        (a, sign(Ed25519PrivateKey.generate(), plan, b)),
    ):
        with pytest.raises(AgentHubError) as exc:
            await send(*invalid)
        assert exc.value.status_code == 409
        assert all(c.status == "PENDING" and not c.observation for c, *_ in rows)
    db.commit.assert_not_awaited()
    assert (await send(a, b))["accepted"] == 2
    assert run.status == "SUCCEEDED"
    monkeypatch.setenv(ex._PUBLIC_KEY_ENV, "rotated")
    replay = await send(b, a)
    assert replay["accepted"] == 0 and replay["duplicates"] == 2
    changed = sign(signer, plan, b.model_copy(update={"cost_cny": "0.0"}))
    with pytest.raises(AgentHubError):
        await send(a, changed)
    stored = rows[1][0].observation["external"]
    assert stored["collector_signature"] == b.collector_signature
    for field in ("collector_signature", "cost_cny"):
        saved = stored.pop(field)
        with pytest.raises(AgentHubError):
            await ex._rows(db, run)
        stored[field] = saved
    stored["checks"]["safety"] = "FAIL"
    stored.update(verdict="FAIL", reason="safety")
    with pytest.raises(AgentHubError):
        await ex._rows(db, run)
