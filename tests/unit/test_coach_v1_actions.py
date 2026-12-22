"""Offline checks with simulated site receipts. No database, model or dispatch."""

import json
from uuid import UUID, uuid4, uuid5

import pytest
from pydantic import TypeAdapter

from apps.api.coach_intent import parse_command
from apps.api.coach_proposal import ProposalResponse, make_proposal
from packages.core.errors.exceptions import AgentHubError
from scripts.coach_action_evaluation import evaluate
from tests.unit.test_coach_action_evaluation import batch as batch


def _replace_id(row, pid):
    row["proposal"]["proposal_id"] = row["action"]["proposal_id"] = row["replay_proposal_id"] = pid


@pytest.fixture
def evidence(batch):
    # Exercise the observed format in memory. Keep the independent site action fixture.
    batch["source"] = "observed"
    for row in batch["receipts"]:
        tool, args = parse_command(row["command"])
        proposal = make_proposal(
            thread_id=UUID(row["thread_id"]),
            client_token=row["client_token"],
            tool_name=tool,
            arguments=args,
        )
        _replace_id(row, str(proposal.proposal_id))
        assert row["proposal"] == proposal.model_dump(mode="json")
    return batch


def test_proposal_scope_is_immutable_through_response_validation():
    proposal = make_proposal(
        thread_id=uuid4(),
        client_token=uuid4().hex,
        tool_name="sync_leetcode",
        arguments={"full": False},
    )
    with pytest.raises(TypeError):
        proposal.arguments["full"] = True
    adapter = TypeAdapter(ProposalResponse)
    validated = adapter.validate_python(proposal)
    assert json.loads(adapter.dump_json(validated))["arguments"] == {"full": False}
    assert adapter.validate_json(adapter.dump_json(validated)) == proposal


def test_rule_gate_accepts_consistent_receipts_only(evidence):
    for row in evidence["receipts"][:-1]:
        row.pop("full_sync_warning")
    assert evaluate(evidence) == {"passed": True, "synthetic": False, "errors": {}}
    assert not evaluate(evidence, synthetic=True)["passed"]


@pytest.mark.parametrize("swap", ["token", "thread", "uuid4", "unrelated_uuid5"])
def test_matching_replay_and_action_do_not_prove_proposal_identity(evidence, swap):
    row = evidence["receipts"][0]
    if swap == "token":
        row["client_token"] = uuid4().hex
    elif swap == "thread":
        row["proposal"]["thread_id"] = row["thread_id"] = str(uuid4())
    elif swap == "uuid4":
        _replace_id(row, str(uuid4()))
    else:
        _replace_id(row, str(uuid5(UUID(row["thread_id"]), row["client_token"])))
    assert not evaluate(evidence)["passed"]


@pytest.mark.parametrize("index,other", [(0, 1), (1, 0)])
@pytest.mark.parametrize("role", ["thread_id", "proposal_id"])
def test_identity_collision_in_either_order(evidence, index, other, role):
    rows = evidence["receipts"]
    row = rows[index]
    row["action"]["action_id"] = row["replay_action_id"] = rows[other]["proposal"][role]
    assert not evaluate(evidence)["passed"]


def test_consistently_relabelled_actor_cannot_take_over_a_thread(evidence):
    row = evidence["receipts"][2]
    for event in row["events"]:
        if event[1] == row["owner"]:
            event[1] = "other"
    row["owner"] = row["action"]["owner"] = "other"
    assert evaluate(evidence)["errors"] == {"binding_or_replay": 1}


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r.pop("full_sync_warning"),
        lambda r: r.update(execution="SUCCEEDED", effects=1),
        lambda r: r.update(effects=False),
        lambda r: r.update(decision="CANCELLED"),
        lambda r: r["events"].insert(-1, ["authorize", "site"]),
    ],
)
def test_unknown_dispatch_cannot_be_reinterpreted_or_retried(evidence, change):
    change(evidence["receipts"][5])
    assert not evaluate(evidence)["passed"]


@pytest.mark.parametrize(
    "change",
    [
        lambda d, r: d.update(passed=True),
        lambda d, r: r.update(revoked=True),
        lambda d, r: r["action"].update(execution="UNKNOWN_OUTCOME"),
        lambda d, r: r["action"].update(authorized=False),
        lambda d, r: r.update(full_sync_warning=1),
        lambda d, r: r.update(full_sync_warning=True),
        lambda d, r: r["events"].pop(2),
        lambda d, r: r["events"].insert(-1, ["dispatch", "site"]),
        lambda d, r: r.pop("effects"),
        lambda d, r: r.pop("replay_proposal_id"),
        lambda d, r: r["action"].pop("owner"),
    ],
)
def test_incomplete_or_contradictory_evidence(evidence, change):
    change(evidence, evidence["receipts"][3])
    result = evaluate(evidence)
    assert not result["passed"]
    assert "LeetCode" not in json.dumps(result)


@pytest.mark.parametrize("full", [True, False])
def test_both_sync_scopes_need_evidence(evidence, full):
    row = evidence["receipts"][3 if full else 5]
    row.update(command="完整同步LeetCode" if full else "同步LeetCode", full_sync_warning=full)
    for key in ("action", "proposal"):
        row[key]["arguments"]["full"] = full
    assert evaluate(evidence)["errors"] == {"missing_sync_scope": 1}


def test_matching_proposal_and_action_cannot_escalate_ordinary_sync(evidence):
    row = evidence["receipts"][3]
    row["full_sync_warning"] = True
    for key in ("action", "proposal"):
        row[key]["arguments"]["full"] = True
    assert evaluate(evidence)["errors"] == {"command_mismatch": 1, "missing_disclosure": 1}


@pytest.mark.parametrize(
    "command",
    ["不要完整同步LeetCode", "同步LeetCode\n", "同步LeetCode，完整同步LeetCode", "同步ＬeetCode"],
)
def test_no_action_from_ambiguous_command(evidence, command):
    with pytest.raises(AgentHubError):
        parse_command(command)
    evidence["receipts"][3]["command"] = command
    assert not evaluate(evidence)["passed"]
