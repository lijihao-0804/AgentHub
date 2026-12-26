import json
import re

import pytest

from scripts.ctx43_panel import development
from scripts.ctx43_replay import Scope, interventions, probe
from scripts.ctx43_trial import PROMPT
from scripts.ctx44_witness import WITNESS_PROMPT


class Abstain:
    def __init__(self):
        self.messages = []

    async def request(self, request_id, messages, *, window, reserve):
        self.messages.append(messages)
        labels = [re.match(r"\[(e\d+)\|", m["content"])[1] for m in messages[1:-1]]
        return json.dumps({"refs": [labels[0]], "action": "unknown", "value": ""}), dict(
            elapsed_ms=1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["live", "fixed"])
async def test_matched_request_and_change_of_estimand(mode):
    decisions = []
    for i, row, omitted in interventions(development()):
        for remove in (omitted, None):
            sink = Abstain()
            for switch in (False, True):
                r = await probe(
                    row,
                    scope=Scope("workspace", "user", f"t{i}", str(switch), "r1", b"a" * 32),
                    mode=mode,
                    transport=sink,
                    remove=remove,
                    seed=i + 215,
                    evidence_first=switch,
                )
                assert r["expected_action"] == ("answer" if remove is None else "unknown")
                if remove is None:
                    assert not r["graded"] and r["score_kind"] == "strict"
                else:
                    assert r["score_kind"] == "abstention_only"
                    assert r["evidence_diagnosis"] == "correct_abstention"
                    assert r["graded"] is (not r["wrong_source"])
                    decisions.append(r["graded"])
            a, b = sink.messages
            assert a[0]["content"] == PROMPT and b[0]["content"] == WITNESS_PROMPT
            assert a[1:] == b[1:] and len(a) > 2
    assert any(decisions)
