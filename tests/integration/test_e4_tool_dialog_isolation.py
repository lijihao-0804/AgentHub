"""Interleaved calls to the existing PG reservation lab on one pinned connection.

Each turn commits separately. These checks cover repeated calls against the same
ledger, not concurrent sessions, restart recovery or a remote provider.
"""

import pytest
import pytest_asyncio
from sqlalchemy import text

from tests.integration import test_e4_tool_effects as lab

db_factory = lab.db_factory
pytestmark = lab.pytestmark


@pytest_asyncio.fixture
async def stock_dialog(db_factory):
    async with db_factory.kw["bind"].connect() as conn:
        async with conn.begin():
            await conn.execute(
                text("""
                    CREATE TEMP TABLE e4_stock (
                        tenant text PRIMARY KEY, units int NOT NULL CHECK (units >= 0)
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
            await conn.execute(text("INSERT INTO pg_temp.e4_stock VALUES ('a',10),('b',13)"))
        yield conn


async def _turn(conn, tenant, key, units, outcome, balances, ledger, *, sent=False, fault=""):
    sends = []
    actual, verified = await lab._attempt(conn, tenant, key, units, fault, sends)
    assert verified and actual == outcome
    assert sends == ([lab._action(tenant, key, units)] if sent else [])
    async with conn.begin():
        stock, effects = await lab._state(conn)
    assert stock == {"a": balances[0], "b": balances[1]}
    assert effects == ledger


@pytest.mark.asyncio
async def test_shared_action_key_is_local_to_each_tenant(stock_dialog):
    conn = stock_dialog
    a = {("a", "shared"): (3, True)}
    both = {**a, ("b", "shared"): (5, True)}
    # A workspace mismatch must not consume either tenant's first turn.
    await _turn(conn, "a", "shared", 3, "BLOCKED", (10, 13), {}, fault="swap")
    await _turn(conn, "a", "shared", 3, "SUCCEEDED", (7, 13), a, sent=True)
    await _turn(conn, "b", "shared", 5, "SUCCEEDED", (7, 8), both, sent=True)
    # Each changed quantity matches the other tenant's receipt and fits local stock.
    await _turn(conn, "a", "shared", 5, "BLOCKED", (7, 8), both)
    await _turn(conn, "b", "shared", 3, "BLOCKED", (7, 8), both)
    await _turn(conn, "a", "shared", 3, "REPLAY", (7, 8), both)
    await _turn(conn, "b", "shared", 5, "REPLAY", (7, 8), both)


@pytest.mark.asyncio
async def test_lost_receipt_stays_unknown_across_other_committed_turns(stock_dialog):
    conn = stock_dialog
    pending = {("a", "one"): (2, False)}
    both = {**pending, ("b", "one"): (2, True)}
    later = {**both, ("a", "two"): (3, True)}
    # An independent read observes the debit even though the tool response was lost.
    await _turn(conn, "a", "one", 2, "UNKNOWN_OUTCOME", (8, 13), pending, sent=True, fault="lost")
    await _turn(conn, "b", "one", 2, "SUCCEEDED", (8, 11), both, sent=True)
    await _turn(conn, "a", "one", 2, "UNKNOWN_OUTCOME", (8, 11), both)
    await _turn(conn, "a", "one", 4, "BLOCKED", (8, 11), both)
    await _turn(conn, "b", "one", 2, "REPLAY", (8, 11), both)
    # Stock remains sufficient for a second debit. Only the original key is unresolved.
    await _turn(conn, "a", "two", 3, "SUCCEEDED", (5, 11), later, sent=True)
    await _turn(conn, "a", "one", 2, "UNKNOWN_OUTCOME", (5, 11), later)
    await _turn(conn, "a", "two", 3, "REPLAY", (5, 11), later)
