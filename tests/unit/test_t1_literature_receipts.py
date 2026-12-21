import sqlite3
from contextlib import closing
from unittest.mock import patch

import mcp_types
import pytest

from apps.literature_mcp import server
from packages.knowledge.literature_library import LiteratureLibraryStore

PAPER = {"paper_id": "W1", "title": "First"}
KEY = {"workspace_id": "alpha", "operation_id": "op-1"}


async def dispatch(store, *, lose_response=False, **overrides):
    handler = server.build_server(object(), library_store=store)._request_handlers[
        "tools/call"
    ].handler
    params = mcp_types.CallToolRequestParams(
        name=server.SAVE_PAPER_TO_LIBRARY,
        arguments={"paper_id": "W1", "fetch_sections": False, **overrides},
    )
    headers = [
        (b"x-agenthub-workspace-id", b"alpha"),
        (b"x-agenthub-context-signature", server.sign_workspace_context("alpha", "s").encode()),
        (b"x-agenthub-idempotency-key", b"op-1"),
    ]
    results = []

    async def app(scope, receive, send):
        result = await handler(None, params)
        await send(result.model_dump_json(by_alias=True))
        results.append(result)

    async def send(payload):
        if lose_response:
            raise TimeoutError("response lost")

    with patch.object(server, "_resolve_any_paper", return_value=PAPER):
        middleware = server._TrustedWorkspaceMiddleware(app, context_secret="s")
        await middleware({"type": "http", "headers": headers}, None, send)
    return results[0]


@pytest.mark.asyncio
async def test_business_rejection_remains_definite():
    with closing(LiteratureLibraryStore()) as store:
        result = await dispatch(store, reading_status="invalid")
        assert result.is_error and not result.structured_content
        assert store.get_save_receipt(**KEY) is None
        assert store.get_paper(workspace_id="alpha", paper_id="W1") is None


def test_aborted_receipt_rolls_back_paper():
    with closing(LiteratureLibraryStore()) as store:
        store._conn.execute(
            "CREATE TRIGGER reject BEFORE INSERT ON paper_save_receipts "
            "BEGIN SELECT RAISE(ABORT, 'reject'); END"
        )
        with pytest.raises(sqlite3.IntegrityError):
            store.save_paper(**KEY, paper=PAPER)
        assert store.get_save_receipt(**KEY) is None
        assert store.get_paper(workspace_id="alpha", paper_id="W1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_available", [True, False])
async def test_post_commit_readback_error(receipt_available):
    with closing(LiteratureLibraryStore()) as store:
        def read(**kwargs):
            if get.call_count == 1:
                return None
            assert not store._conn.in_transaction
            if not receipt_available:
                store._conn.execute("DROP TABLE paper_save_receipts")
            raise sqlite3.OperationalError("readback")

        with patch.object(store, "get_paper", side_effect=read) as get:
            result = await dispatch(store)
            assert get.call_count == 2
        assert store.get_paper(workspace_id="alpha", paper_id="W1").title == "First"
        if receipt_available:
            assert not result.is_error
            assert result.structured_content["paper"] == store.get_save_receipt(**KEY).to_dict()
        else:
            assert result.is_error
            assert result.structured_content == {
                "dispatch_state": "UNKNOWN_OUTCOME",
                "operation_id": "op-1",
            }


@pytest.mark.asyncio
async def test_lost_response_read_only_reconciliation_after_reopen(tmp_path):
    path = tmp_path / "library.sqlite"
    with closing(LiteratureLibraryStore(path)) as store:
        with pytest.raises(TimeoutError, match="response lost"):
            await dispatch(store, lose_response=True)
    with closing(LiteratureLibraryStore(path)) as store:
        store.save_paper(workspace_id="alpha", paper={**PAPER, "title": "Later"})
        store._conn.execute("PRAGMA query_only = ON")
        receipt = store.get_save_receipt(**KEY)
        assert receipt.title == "First"
        assert store.get_save_receipt(workspace_id="beta", operation_id="op-1") is None
        with patch.object(store, "save_paper") as write:
            replay = await dispatch(store)
            assert replay.structured_content["paper"] == receipt.to_dict()
            conflict = await dispatch(store, notes="different")
            assert conflict.is_error and not conflict.structured_content
            write.assert_not_called()
        assert store.get_paper(workspace_id="alpha", paper_id="W1").title == "Later"
