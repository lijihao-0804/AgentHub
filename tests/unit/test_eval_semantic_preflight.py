import hashlib
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql import asyncpg

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import contamination as preflight

POLICY = {"encoder_hash": "a" * 64, "threshold": 0.85}
SOURCE = {"semantic_exclusion": POLICY}


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        [],
        {},
        {**POLICY, "extra": 1},
        {"threshold": 0.85},
        *[{**POLICY, "encoder_hash": h} for h in ("A" * 64, "a" * 63, None)],
        *[
            {**POLICY, "threshold": t}
            for t in (True, "0.85", 0, -1, 1.01, float("nan"), float("inf"))
        ],
    ],
)
def test_policy(invalid):
    preflight.validate_exclusions(SOURCE)
    with pytest.raises(AgentHubError) as caught:
        preflight.validate_exclusions({"semantic_exclusion": invalid})
    assert (caught.value.code, caught.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)
    assert POLICY["encoder_hash"] not in caught.value.message


@pytest.mark.parametrize(
    "invalid", [None, {}, {"answer": False}, {"answer": "  "}, {"answer": "x" * 8193}]
)
def test_reference(invalid):
    preflight.validate_semantic_reference({}, invalid)
    preflight.validate_semantic_reference(SOURCE, {"answer": "valid"})
    with pytest.raises(AgentHubError) as caught:
        preflight.validate_semantic_reference(SOURCE, invalid)
    assert caught.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [False, True, None, RuntimeError("private")])
async def test_threaded_match(monkeypatch, result):
    ws, kb, doc, rev = (uuid4() for _ in range(4))
    caller = threading.get_ident()
    threads = []

    def match(answers, documents, **kwargs):
        threads.append(threading.get_ident())
        if isinstance(result, Exception):
            raise result
        return result

    matcher = Mock(side_effect=match)
    monkeypatch.setitem(
        sys.modules, "packages.evaluation.semantic_match", SimpleNamespace(matches=matcher)
    )
    digest = hashlib.sha256(b"private").hexdigest()
    session = AsyncMock()
    session.execute.side_effect = [[(POLICY, "answer")], [(rev, kb, doc, 0, digest, "private")]]
    check = preflight._check_semantic(session, ws, {rev: (kb, doc)}, (), 1)
    if result is False:
        await check
    else:
        with pytest.raises(AgentHubError) as caught:
            await check
        code = "SEMANTIC_MATCH" if result is True else "UNVERIFIABLE"
        assert caught.value.code == "EVALUATION_KNOWLEDGE_" + code
        assert "private" not in caught.value.message
    matcher.assert_called_once_with(["answer"], [["private"]], **POLICY)
    assert threads[0] != caller
    for call in session.execute.await_args_list:
        call.args[0].compile(dialect=asyncpg.dialect())


@pytest.mark.asyncio
async def test_missing_snapshot_is_unverifiable():
    ws = uuid4()
    variant = SimpleNamespace(
        workspace_id=ws,
        effective_knowledge_snapshots=[
            {
                "binding_mode": "LATEST",
                "knowledge_base_id": str(uuid4()),
                "snapshot_id": str(uuid4()),
                "snapshot_content_hash": "a" * 64,
            }
        ],
    )
    session = AsyncMock()
    session.execute.side_effect = [
        [(False, None, False, None, True)],
        SimpleNamespace(all=lambda: []),
    ]
    with pytest.raises(AgentHubError) as caught:
        await preflight.assert_clean_knowledge(
            session, workspace_id=ws, dataset_version_id=uuid4(), split="DEV", variants=[variant]
        )
    assert caught.value.code == "EVALUATION_KNOWLEDGE_UNVERIFIABLE"
    markers, membership = session.execute.await_args_list
    assert "expected" not in str(markers.args[0].compile(dialect=asyncpg.dialect()))
    assert "document_revisions" in str(membership.args[0].compile(dialect=asyncpg.dialect()))
