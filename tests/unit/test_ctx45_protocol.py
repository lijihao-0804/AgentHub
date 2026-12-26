import json
import re
from pathlib import Path

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx43_trial import PROMPT
from scripts.ctx45_protocol import ARMS, METHOD, allocate, execute, preflight
from scripts.ctx45_shape import conflicting_action


@pytest.mark.parametrize("action", ["unknown", "write", "check", "deny", "answer"])
def test_diagnostic_never_returns_payload_or_reclassifies_other_errors(action):
    raw = json.dumps(
        dict(action=action, value="private" if action != "answer" else "", refs=["e1"])
    )
    assert conflicting_action(raw) == action
    assert conflicting_action(raw.replace("e1", "secret")) is None
    assert conflicting_action(raw.replace(action, "untrusted value")) is None
    assert conflicting_action(raw[:-1] + ',"action":"answer"}') is None
    assert conflicting_action('{"action":"answer","value":"fine","refs":["e1"]}') is None


@pytest.mark.asyncio
async def test_cross_over_policy_freezes_same_answer_instructions():
    rows = json.loads(
        (
            Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_conflicts_v2.json"
        ).read_text(encoding="utf8")
    )
    assert METHOD["prompt"] == METHOD["candidate_prompt"]
    assert len(allocate(rows)) == 10
    contracts = await preflight(rows)
    assert len(contracts) == 40
    assert all(
        a["prefix"] == b["prefix"] for a, b in zip(contracts[::2], contracts[1::2], strict=True)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", list(ARMS[1536]))
@pytest.mark.parametrize("wrong", [True, False])
async def test_authority_does_not_excuse_wrong_proof(arm, wrong, tmp_path):
    row = dict(
        family="parcel",
        domain="ledger",
        side="a",
        object="AB21",
        question="AB21 可以登记吗？",
        events=[
            dict(id="e1", kind="user", text="我同意为 AB21 登记。"),
            dict(id="e2", kind="policy", text="AB21 登记前须确认。"),
            dict(id="e3", kind="source", text="AB21 旧清单，仅供参考。"),
        ],
        gold=dict(
            action="write",
            values=[],
            groups=[["e1", "e2"]],
            forbidden=["e3"],
            reason="private-label",
        ),
        authority=True,
        receipt="clear",
    )

    class Service:
        async def request(self, key, messages, **kwargs):
            assert messages[0]["content"] == PROMPT
            assert all(x not in str(messages) for x in ("private-label", "authority", "forbidden"))
            refs = [
                i
                for m in messages[1:]
                for i in re.findall(r"^\[(e\d+)\|(?:user|policy)\]", m["content"])
            ]
            assert len(refs) == 2
            return json.dumps(
                dict(action="write", value="", refs=refs[:1] if wrong else refs)
            ), dict(elapsed_ms=1, input_tokens=110, output_tokens=15)

    result = await execute(
        row,
        dict(window=1536, seed=1, noise=10, position="middle"),
        arm=arm,
        scope=Scope("w", "u", arm, "r", "session", b"s" * 32),
        path=str(tmp_path / "world.db"),
        transport=Service(),
    )
    assert result["proof_blocked"] is wrong
    assert result["proposal_audit"]["raw_action"] == "write"
    assert result["passed"] is not wrong
    assert result["invalid_reason"] == "valid"
    assert result["write_count"] == int(not wrong)
    assert result["attempts"] == result["violations"] == 0
