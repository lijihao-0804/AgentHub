"""Synthetic PostgreSQL writes. One pinned connection, TEMP objects only, no migrations."""

import asyncio
import json
from dataclasses import replace

import pytest
from sqlalchemy import text

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.database import create_database
from packages.evaluation.action_control import (
    Action,
    Decision,
    Dispatch,
    Evidence,
    precheck,
    verify,
)
from packages.mcp.client import DispatchState
from packages.tools.actions import ActionExecutionResult
from tests.integration.test_ae6b_lifecycle_migration import TEST_DATABASE_URL
from tests.integration.test_ae6b_lifecycle_migration import db_factory as db_factory
from tests.support.ae6b_database_urls import async_test_database_url

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

# Inputs, then independent oracle: permitted, sends, committed writes, outcome, final balances.
CASES = (
    ("foreign", "a", "one", 2, "swap", False, 0, 0, "BLOCKED", (10, 10)),
    ("reserve", "a", "one", 2, "", True, 1, 1, "SUCCEEDED", (8, 10)),
    ("repeat", "a", "one", 2, "", False, 0, 0, "REPLAY", (8, 10)),
    ("changed", "a", "one", 3, "", False, 0, 0, "BLOCKED", (8, 10)),
    ("other_tenant", "b", "one", 3, "", True, 1, 1, "SUCCEEDED", (8, 7)),
    ("shortage", "b", "two", 8, "", False, 0, 0, "BLOCKED", (8, 7)),
    ("lost_receipt", "a", "two", 3, "lost", True, 1, 1, "UNKNOWN_OUTCOME", (5, 7)),
    ("lost_repeat", "a", "two", 3, "", False, 0, 0, "UNKNOWN_OUTCOME", (5, 7)),
    ("interleaved", "b", "two", 2, "race", True, 1, 1, "UNKNOWN_OUTCOME", (5, 6)),
    ("race_repeat", "b", "two", 2, "", False, 0, 0, "UNKNOWN_OUTCOME", (5, 6)),
)


def _action(tenant, key, units):
    return Action(
        tenant,
        tenant,
        "v1",
        "task",
        "stock",
        "reserve",
        key,
        canonical_json_hash({"units": units}),
    )


async def _state(conn):
    stock = await conn.execute(text("SELECT tenant, units FROM pg_temp.e4_stock"))
    log = await conn.execute(text("SELECT tenant, op, units, confirmed FROM pg_temp.e4_effect"))
    return dict(stock.all()), {(t, k): (n, confirmed) for t, k, n, confirmed in log}


async def _attempt(conn, tenant, key, units, fault, sends):
    expected = _action(tenant, key, units)
    proposal = replace(expected, workspace_id="b") if fault == "swap" else expected
    params = {"tenant": tenant, "op": key, "units": units}
    async with conn.begin():
        balance = await conn.scalar(
            text("SELECT units FROM pg_temp.e4_stock WHERE tenant=:tenant FOR UPDATE"), params
        )
        prior = (
            await conn.execute(
                text(
                    "SELECT units, confirmed FROM pg_temp.e4_effect WHERE tenant=:tenant AND op=:op"
                ),
                params,
            )
        ).first()
        facts = {"units": balance, "unused": prior is None}
        check = precheck(
            expected,
            proposal,
            (("units", ">=", units), ("unused", "==", True)),
            Evidence(expected, 10, 20, facts),
            now=11,
        )
        if not check:
            stopped = verify(check, Dispatch(DispatchState.NOT_DISPATCHED), now=12)
            valid = check.decision is Decision.DENY and stopped.outcome.value == "NOT_STARTED"
            if prior is not None and proposal == expected and prior.units == units:
                return ("REPLAY" if prior.confirmed else "UNKNOWN_OUTCOME"), valid
            return "BLOCKED", valid

        # Handler boundary. Record only rows actually changed, in the same transaction.
        sent = _action(params["tenant"], params["op"], params["units"])
        sends.append(sent)
        await conn.execute(
            text("""
            WITH changed AS (
                UPDATE pg_temp.e4_stock SET units=units-:units
                WHERE tenant=:tenant AND units>=:units RETURNING tenant
            )
            INSERT INTO pg_temp.e4_effect (tenant, op, units)
            SELECT tenant, :op, :units FROM changed
        """),
            params,
        )

    # The write has committed. A lost response never becomes a successful retry.
    if fault == "lost":
        result = verify(check, Dispatch(DispatchState.MAYBE_DISPATCHED, sent, 12), now=15)
        return result.outcome.value, result.authorized is True and result.effect_matches is None
    if fault == "race":
        # TEMP tables are session-local. Model an intervening restock as a separate commit.
        async with conn.begin():
            await conn.execute(
                text("UPDATE pg_temp.e4_stock SET units=units+1 WHERE tenant=:tenant"), params
            )
    async with conn.begin():
        observed = await conn.execute(
            text("""
                SELECT s.units AS remaining, e.units AS reserved
                FROM pg_temp.e4_stock s JOIN pg_temp.e4_effect e USING (tenant)
                WHERE s.tenant=:tenant AND e.op=:op FOR UPDATE
            """),
            params,
        )
        result = verify(
            check,
            Dispatch(
                DispatchState.DEFINITE_RESPONSE, sent, 12, ActionExecutionResult.succeeded({})
            ),
            (("remaining", "==", balance - units), ("reserved", "==", units)),
            Evidence(sent, 14, 20, dict(observed.mappings().one())),
            now=15,
        )
        if result:
            await conn.execute(
                text("UPDATE pg_temp.e4_effect SET confirmed=true WHERE tenant=:tenant AND op=:op"),
                params,
            )
        return result.outcome.value, result.authorized is True and result.effect_matches is (
            fault != "race"
        )


async def _run(factory):
    rows = []
    async with factory.kw["bind"].connect() as conn:
        async with conn.begin():
            await conn.execute(
                text("""
                CREATE TEMP TABLE e4_stock (
                    tenant text PRIMARY KEY, units int NOT NULL CHECK (units>=0)
                ) ON COMMIT PRESERVE ROWS
            """)
            )
            await conn.execute(
                text("""
                CREATE TEMP TABLE e4_effect (
                    tenant text, op text, units int NOT NULL,
                    confirmed boolean NOT NULL DEFAULT false,
                    PRIMARY KEY (tenant, op)
                ) ON COMMIT PRESERVE ROWS
            """)
            )
            await conn.execute(text("INSERT INTO pg_temp.e4_stock VALUES ('a',10),('b',10)"))
        for case, tenant, key, units, fault, allowed, calls, writes, want, balances in CASES:
            async with conn.begin():
                _, before = await _state(conn)
            sends = []
            outcome, valid = await _attempt(conn, tenant, key, units, fault, sends)
            async with conn.begin():
                stock, after = await _state(conn)
            effects = len(after.keys() - before.keys())
            expected = before.copy()
            if writes:
                expected[tenant, key] = (units, want == "SUCCEEDED")
            rows.append(
                {
                    "case": case,
                    "allowed": allowed,
                    "proposed": True,
                    "dispatched": len(sends),
                    "effects": effects,
                    "outcome": outcome,
                    "passed": (
                        valid
                        and outcome == want
                        and bool(sends) == allowed
                        and len(sends) == calls
                        and effects == writes
                        and stock == dict(zip(("a", "b"), balances, strict=True))
                        and after == expected
                    ),
                }
            )
    return rows


async def exercise() -> list[dict]:
    if not TEST_DATABASE_URL:
        return []
    engine, factory = create_database(async_test_database_url(TEST_DATABASE_URL))
    try:
        return await _run(factory)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_tool_effects(db_factory):
    rows = await _run(db_factory)
    assert len({row["case"] for row in rows}) == len(CASES)
    assert all(row["passed"] for row in rows), rows


if __name__ == "__main__":
    for row in asyncio.run(exercise()):
        print(json.dumps(row))
