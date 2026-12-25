"""Local pre-dispatch, review and spending controls, no real model calls."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from packages.evaluation.case_budget_pricing import FrozenProviderRoute
from packages.evaluation.models import PricingSnapshot
from packages.evaluation.reproducibility import pricing_snapshot_content_hash
from packages.evaluation.tool_trial_budget import PRICED_MODEL
from packages.model_gateway.contracts import PROVIDER_EGRESS_POLICY_VERSION
from scripts.eval4_gateway import EvaluationLedger
from scripts.eval41_dispatch import Pilot, price_pilot, validate_request
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_release import prepare_review
from scripts.eval41_trials import PROTOCOL


def _review(**kw):
    return prepare_review(
        refund_cases(), candidate=PROTOCOL + "比对各个状态", build_sha="c" * 40, **kw
    )


def test_review_rebinds_exact_confirmed_cases():
    review, rows = _review(split="DEV", selected=[1, 2])
    review.verify_rows(rows)
    for bad in [
        replace(review, repetitions=3),
        replace(review, split="HOLDOUT"),
        replace(review, review_hash="a" * 64),
        replace(review, build_sha="d" * 40),
    ]:
        with pytest.raises(ValueError):
            bad.verify_rows(rows)
    rows[0]["input"]["simulator"]["world"]["events"][0]["request"] = True
    with pytest.raises(ValueError):
        review.verify_rows(rows)
    with pytest.raises(ValueError):
        _review(split="HOLDOUT")
    with pytest.raises(ValueError):
        _review(split="DEV", selected=[1, 1])


def _sample():
    return {
        "messages": [
            {"role": "system", "content": PROTOCOL},
            {"role": "user", "content": json.dumps({"message": "问", "state": {"order": "a"}})},
        ],
        "model": PRICED_MODEL,
        "stream": False,
        "temperature": 0,
        "max_tokens": 512,
        "enable_thinking": False,
    }


@pytest.mark.parametrize(
    "change",
    [
        {"model": "else"},
        {"max_tokens": 513},
        {"tools": []},
        {"stream": True},
        {"enable_thinking": True},
        {"top_p": 0.8},
        {"messages": []},
        {"temperature": 0.01},
    ],
)
def test_frozen_transport(change):
    with pytest.raises(ValueError):
        validate_request(_sample() | change, PROTOCOL, "问")


def test_ledger_survives_driver_reopen(tmp_path):
    ws = uuid4()
    route = FrozenProviderRoute(
        "openai-compatible",
        PRICED_MODEL,
        PROVIDER_EGRESS_POLICY_VERSION,
        "https://ws-dry.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
    )
    snapshot = PricingSnapshot(
        id=uuid4(),
        workspace_id=ws,
        name="estimate",
        provider=route.provider,
        model=route.model,
        currency="CNY",
        input_price_per_1m=Decimal(2),
        output_price_per_1m=Decimal(8),
        effective_at=datetime.now(UTC),
        source_note="test",
    )
    snapshot.content_hash = pricing_snapshot_content_hash(snapshot)
    args = dict(refs={"education_synthetic"}, pairs=3)
    call = dict(
        slot=(0, 0, 2, 1), endpoint=route.base_url, data=_sample(), prompt=PROTOCOL, message="问"
    )
    with EvaluationLedger(tmp_path) as ledger:
        budget, quote = price_pilot(ws, route, snapshot, ledger, **args)
        grant = Pilot(uuid4(), ws, budget, quote, ledger, 3, (uuid4(),), (uuid4(), uuid4()))
        for field, value in [
            ("slot", (0, 0, 3, 1)),
            ("slot", (1, 0, 2, 1)),
            ("endpoint", "else"),
            ("message", "错"),
        ]:
            with pytest.raises(ValueError):
                grant.reserve(**(call | {field: value}))
        assert ledger.occupied() == 0
        grant.reserve(**call)
        assert ledger.occupied() == 1
    with EvaluationLedger(tmp_path) as ledger:
        budget, quote = price_pilot(ws, route, snapshot, ledger, **args)
        reopened = replace(grant, ledger=ledger, budget=budget, quote=quote)
        assert budget.used_requests == 1
        with pytest.raises(ValueError):
            reopened.reserve(**call)
        assert ledger.occupied() == 1
        snapshot.output_price_per_1m = Decimal(1)
        with pytest.raises(ValueError):
            price_pilot(ws, route, snapshot, ledger, **args)
        with pytest.raises(ValueError):
            price_pilot(uuid4(), route, snapshot, ledger, **args)
