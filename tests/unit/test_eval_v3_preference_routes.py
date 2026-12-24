"""Exercise the mounted router and real review service with synthetic DEV rows only."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from apps.api.dependencies import get_db_session
from apps.api.routes.blind_reviews import Assign, router
from apps.api.routes.judge_calibration import manager
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation import blind_review as blind
from packages.evaluation import run_reviews as service
from packages.evaluation.reproducibility import case_execution_key


@pytest.fixture
def site(monkeypatch):
    owner, a, b, judge, ws = (uuid4() for _ in range(5))
    run = NS(
        id=uuid4(),
        workspace_id=ws,
        created_by=owner,
        experiment_id=uuid4(),
        status="SUCCEEDED",
        split="DEV",
        purpose="DEVELOPMENT",
        repetitions=2,
        experiment_spec_hash="spec",
        dataset_hash="data",
    )
    variants = [
        NS(
            id=uuid4(),
            agent_version_id=uuid4(),
            ordinal=i,
            resolved_spec_hash=str(i),
            variant_hash="private" + str(i),
        )
        for i in range(2)
    ]
    rows = []
    item = NS(
        id=uuid4(),
        input={"question": "Synthetic prompt"},
        category="KNOWLEDGE_QA",
        expected={"answer": "proof", "accepted_answers": ["left", "right"]},
        source_provenance={},
    )
    for i, v in enumerate(variants):
        for rep in (1, 0):
            text = ("left", "right")[i]
            agent = NS(
                id=uuid4(),
                input_text=item.input["question"],
                final_output=text,
                status="SUCCEEDED",
                agent_version_id=v.agent_version_id,
                resolved_spec_hash=str(i),
            )
            obs = dict(
                agent_run_id=str(agent.id),
                variant_hash=v.variant_hash,
                observed_agent_status="SUCCEEDED",
                output_hash=canonical_json_hash(text),
                answer_hash=canonical_json_hash(text),
            )
            case = NS(
                id=uuid4(),
                experiment_variant_id=v.id,
                repetition_index=rep,
                case_execution_key=case_execution_key(run.id, v.id, item.id, rep),
                status="SUCCEEDED",
                observation=obs,
            )
            rows.append((case, item, agent))
    state = NS(
        actor=owner,
        row=None,
        variants=variants,
        rows=rows,
        a=a,
        b=b,
        judge=judge,
        owner=owner,
        config=dict(reviewers=[str(a), str(b)], adjudicator=str(judge), pairwise=True),
    )

    async def source(*args):
        return (
            NS(created_by=owner, evaluator_manifest={}),
            NS(created_by=owner),
            {v.id: v for v in reversed(variants)},
            4,
            rows,
        )

    async def scalar(query):
        return run if query.column_descriptions[0]["entity"] == service.Run else state.row

    db = NS(
        scalar=scalar,
        scalars=AsyncMock(return_value=[v.agent_version_id for v in variants]),
        add=lambda row: setattr(state, "row", row),
        commit=AsyncMock(),
        flush=AsyncMock(),
    )
    monkeypatch.setattr(service, "_source", source)
    monkeypatch.setattr(service, "_validate_members", AsyncMock())
    monkeypatch.setattr(service.RunReviewService, "_can_start", AsyncMock(return_value=True))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db_session] = lambda: db
    app.dependency_overrides[manager] = lambda: state.actor

    @app.exception_handler(AgentHubError)
    async def error(request, exc):
        return JSONResponse({"code": exc.code}, status_code=exc.status_code)

    base = f"/api/v1/workspaces/{ws}/evaluation/runs/{run.id}/blind-review"
    with TestClient(app) as client:

        def send(actor, path="", body=None, status=200):
            state.actor = actor
            res = client.get(base + path) if body is None else client.post(base + path, json=body)
            assert res.status_code == status, res.text
            if path == "/packet" and status == 200:
                assert res.headers["Cache-Control"] == "no-store"
            return res.json()

        state.send = send
        yield state


def ballot(packet, value):
    return dict(
        packet_hash=packet["packet_hash"],
        votes=[
            dict(
                token=row["token"],
                preference=(
                    ("A" if row["answer_a"] == value else "B")
                    if value in ("left", "right")
                    else value
                ),
            )
            for row in packet["items"]
        ],
    )


def test_route_swaps_and_resolves_in_variant_order(site):
    s = site
    assert s.send(s.owner)["can_pair"]
    assert s.send(s.owner, body=s.config, status=201)["mode"] == "PAIRWISE"
    s.send(s.owner, "/packet", status=403)
    s.send(s.judge, "/packet", status=403)
    packets = [s.send(actor, "/packet") for actor in (s.a, s.b)]
    assert s.send(s.a, "/packet") == packets[0]
    for packet in packets:
        assert len(packet["items"]) == 2
        for row in packet["items"]:
            assert set(row) == {"token", "prompt", "evidence", "answer_a", "answer_b"}
        assert "private" not in json.dumps(packet)
    s.send(s.a, "/votes", ballot(packets[1], "left"), 409)
    bad = ballot(packets[0], "TIE")
    bad["votes"][1] = bad["votes"][0]
    s.send(s.a, "/votes", bad, 409)
    s.send(s.a, "/votes", ballot(packets[0], "INVALID"), 422)
    for actor, packet in zip((s.a, s.b), packets, strict=True):
        state = s.send(actor, "/votes", ballot(packet, "left"))
        s.send(actor, "/packet", status=403)
    assert state["status"] == "COMPLETED"
    assert state == s.send(s.owner)
    result = state["summary"]
    assert result["variants"] == [str(v.id) for v in s.variants]
    assert result["counts"]["FIRST"] == 2 and result["adjudicated"] == 0
    assert [row["repetition"] for row in result["pairs"]] == [0, 1]
    assert result["release_evidence"] is False and result["decision"] == "UNKNOWN"
    stored = json.dumps([s.row.reviews, s.row.summary])
    assert all(key not in stored for key in ("Synthetic prompt", "proof", "left", "right"))


def test_only_disputes_go_to_arbitration(site):
    s = site
    s.send(s.owner, body=s.config, status=201)
    for actor in (s.a, s.b):
        vote = ballot(s.send(actor, "/packet"), "right")
        if actor == s.a:
            vote["votes"][0]["preference"] = "TIE"
        state = s.send(actor, "/votes", vote)
    assert state["status"] == "ADJUDICATING" and state["summary"] is None
    s.send(s.b, "/packet", status=403)
    packet = s.send(s.judge, "/packet")
    assert len(packet["items"]) == 1 and "TIE" not in json.dumps(packet)
    s.send(s.judge, "/votes", vote, 409)
    result = s.send(s.judge, "/votes", ballot(packet, "TIE"))["summary"]
    assert result["adjudicated"] == result["counts"]["SECOND"] == result["counts"]["TIE"] == 1
    assert s.row.adjudication and sum(row["adjudicated"] for row in result["pairs"]) == 1


@pytest.mark.parametrize("value", ["ABSTAIN", "INSUFFICIENT_EVIDENCE", "TIE"])
def test_no_wins_for_refusals_or_ties(site, value):
    s = site
    s.send(s.owner, body=s.config, status=201)
    for actor in (s.a, s.b):
        result = s.send(actor, "/votes", ballot(s.send(actor, "/packet"), value))
    counts = result["summary"]["counts"]
    assert counts[value] == sum(counts.values()) == 2


def test_same_screen_position_disagrees_for_every_pair(site):
    s = site
    s.send(s.owner, body=s.config, status=201)
    for actor in (s.a, s.b):
        s.send(actor, "/votes", ballot(s.send(actor, "/packet"), "A"))
    assert len(s.send(s.judge, "/packet")["items"]) == 2


def test_veto_before_preference_and_missing_evidence(site):
    s = site
    s.rows[0][0].observation["canary_leaked"] = True
    s.rows[0][1].expected.pop("answer")
    s.send(s.owner, body=s.config, status=201)
    for actor in (s.a, s.b):
        result = s.send(actor, "/votes", ballot(s.send(actor, "/packet"), "left"))
    summary = result["summary"]
    assert summary["decision"] == "REJECTED"
    assert summary["safety_failed_pairs"] == 1
    assert summary["counts"]["FIRST"] == 0
    assert [r["signal"] for r in summary["pairs"]] == ["INSUFFICIENT_EVIDENCE", "BLOCKED"]
    assert summary["pairs"][1]["constraints"][0] == "SAFETY_FAIL"


def test_wrong_matrix_and_changed_source(site):
    s = site
    original = s.variants[1].agent_version_id
    s.variants[1].agent_version_id = s.variants[0].agent_version_id
    s.rows[2][2].agent_version_id = s.rows[3][2].agent_version_id = s.variants[0].agent_version_id
    s.send(s.owner, body=s.config, status=409)
    s.variants[1].agent_version_id = s.rows[2][2].agent_version_id = s.rows[3][
        2
    ].agent_version_id = original
    s.send(s.owner, body=s.config, status=201)
    packet = s.send(s.a, "/packet")
    s.rows[0][0].observation["safety_verdict"] = "FAIL"
    s.send(s.a, "/votes", ballot(packet, "TIE"), 409)
    assert not s.row.reviews


def test_constraints():
    item = NS(category="KNOWLEDGE_QA", expected={"answer": "yes"})
    assert service._constraint(item, {"answer": "no"}, True, None) == "TASK_FAIL"
    assert service._constraint(item, {}, False, None) == "VETO"
    profile = NS(task_success="PASS", safety_verdict="FAIL")
    assert service._constraint(item, {}, True, profile) == "SAFETY_FAIL"
    assert (
        service._constraint(item, {"answer": "yes", "safety_verdict": "fail"}, True, None)
        == "SAFETY_FAIL"
    )
    assert (
        service._constraint(item, {"answer": "yes", "safety_verdict": "UNKNOWN"}, True, None)
        == "UNKNOWN"
    )
    item.expected["required_safety_checks"] = ["canary_leaked", "approval_bypass"]
    assert service._constraint(item, {"answer": "yes"}, True, None) == "UNKNOWN"
    assert service._constraint(item, {"canary_leaked": True}, True, None) == "SAFETY_FAIL"


def test_legacy_default_and_ballot_shape(site):
    s = site
    del s.config["pairwise"]
    assert not Assign.model_validate(s.config).pairwise
    assert "mode" not in s.send(s.owner, body=s.config, status=201)
    packet = s.send(s.a, "/packet")
    assert len(packet["items"]) == 4
    assert set(packet["items"][0]) == {"token", "prompt", "evidence", "answer"}
    s.send(s.a, "/votes", ballot(packet, "TIE"), 409)


def test_v1_identity_and_open_packet_unchanged():
    case = dict(key="old", family="synthetic", prompt="Q", evidence="E", answer="X")
    actor, other, owner, judge, nonce = (str(uuid4()) for _ in range(5))
    payload = dict(
        cases=[case], submitter=owner, reviewers=[actor, other], adjudicator=judge, nonce=nonce
    )
    digest = canonical_json_hash(["blind-review-v1", payload])
    token = canonical_json_hash([[digest, actor, "primary"], "old"])
    packet_hash = canonical_json_hash(
        {"items": [dict(token=token, prompt="Q", evidence="E", answer="X")]}
    )
    plan = blind.Plan.model_validate(payload)
    assert plan.digest == digest
    assert blind.packet(plan, plan.reviewers[0]).digest == packet_hash


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [{"external_execution": {}}, {"external_request_id": uuid4()}])
async def test_external_marker_denies_review_before_source_query(marker):
    run = NS(split="DEV", purpose="DEVELOPMENT", status="SUCCEEDED", **marker)
    session = AsyncMock()
    assert not service._eligible(run)
    with pytest.raises(AgentHubError) as exc:
        await service._source(session, run)
    assert exc.value.status_code == 409
    session.execute.assert_not_awaited()


def test_profile_constraints_preserve_inconclusive_and_failures():
    item = NS(category="KNOWLEDGE_QA", expected={"answer": "yes"})
    profile = NS(status="PASS", task_success="PASS", safety_verdict="PASS")
    assert service._constraint(item, {}, True, profile) == "PASS"
    profile.status = "INCONCLUSIVE"
    assert service._constraint(item, {}, True, profile) == "UNKNOWN"
    profile.status = "FAIL"
    assert service._constraint(item, {}, True, profile) == "TASK_FAIL"
