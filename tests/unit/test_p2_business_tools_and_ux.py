"""P2 regression tests: warehouse atomic rebuild, ops baseline/log redaction, commerce Decimal precision."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from apps.commerce_mcp.commerce_data import ORDERS, CommerceError, record_issued_refund
from apps.ops_mcp.incident_data import DEPLOYED_AT, format_timestamp, query_metrics
from apps.ops_mcp.server import _rollback
from apps.warehouse_mcp import warehouse as wh_mod


def test_warehouse_atomic_rebuild_preserves_existing_db_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "demo.sqlite3"
    wh = wh_mod.Warehouse(db_path)
    wh.build()
    before = {t["name"]: t["row_count"] for t in wh.list_tables()["tables"]}
    assert before["signups"] > 0

    def _boom():
        raise RuntimeError("injected seed failure")

    monkeypatch.setattr(wh_mod, "build_seed", _boom)
    with pytest.raises(RuntimeError, match="injected seed failure"):
        wh.build()

    after = {t["name"]: t["row_count"] for t in wh.list_tables()["tables"]}
    assert after == before


def test_ops_baseline_strictly_predates_deploy_timestamp() -> None:
    from datetime import timedelta

    at_deploy = format_timestamp(DEPLOYED_AT)
    res_at_deploy = query_metrics(
        service="checkout-api",
        metric="http_5xx_rate",
        from_time=at_deploy,
        to_time=format_timestamp(DEPLOYED_AT + timedelta(minutes=10)),
    )
    assert res_at_deploy["summary"]["baseline"] is None

    res_crossing = query_metrics(
        service="checkout-api",
        metric="http_5xx_rate",
        from_time=format_timestamp(DEPLOYED_AT - timedelta(minutes=10)),
        to_time=format_timestamp(DEPLOYED_AT + timedelta(minutes=10)),
    )
    assert res_crossing["summary"]["baseline"] is not None


@pytest.mark.asyncio
async def test_ops_rollback_default_log_omits_free_text_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_reason = "SYNTHETIC_PII_TOKEN_998877"
    with caplog.at_level(logging.WARNING, logger="apps.ops_mcp.server"):
        payload = await _rollback(
            {
                "service": "checkout-api",
                "target_version": "5.4.1",
                "reason": secret_reason,
            },
            mode="succeed",
        )
    assert payload["status"] == "COMPLETED"
    assert all(secret_reason not in rec.getMessage() for rec in caplog.records)


def test_commerce_refund_rejects_excess_decimal_precision() -> None:
    order = ORDERS[0]
    with pytest.raises(CommerceError, match="precision"):
        record_issued_refund(
            order["order_ref"],
            amount=5.015,
            currency=order["currency"],
            reason="precision test",
            issued_at="2026-12-02T00:00:00Z",
        )
