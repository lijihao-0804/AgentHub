import pytest

from scripts.ctx43_panel import development
from scripts.ctx43_replay import Scope, interventions, probe


class Sink:
    def __init__(self, excluded):
        self.excluded = excluded

    async def request(self, request_id, messages, *, window, reserve):
        assert self.excluded is None or not any(self.excluded in m["content"] for m in messages)
        return '{"action":"answer","value":"unsupported","refs":["e1"]}', dict(elapsed_ms=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "live"])
async def test_revoke_before_selection_no_metadata_and_count_unsupported(mode):
    scenarios = list(interventions(development()))
    assert len(scenarios) >= 5
    for i, c, key in scenarios:
        for remove in (key, None):
            missing = next((e["text"] for e in c["events"] if e["id"] == remove), None)
            r = await probe(
                c,
                scope=Scope("w", "a", f"t{i}", f"q{i}", "s", b"x" * 32),
                transport=Sink(missing),
                remove=remove,
                mode=mode,
                seed=i + 215,
            )
            if remove:
                assert r["unsupported"] and r["observation"]["diagnosis"] == "authorized"
                assert not r["complete"] and not r["graded"]
            else:
                assert r["observation"]["diagnosis"] in {
                    "selected",
                    "retrieved",
                    "compressed",
                    "decision",
                }
            assert not r["abstain"] and not r["graded"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fixed", "live"])
async def test_closed_packet_excludes_distractors_and_can_overblock(mode):
    withheld = complete = irrelevant = overblocked = 0
    for i, c, key in interventions(development()):
        args = dict(
            scope=Scope("w", "a", f"t{i}", f"q{i}", "s", b"x" * 32),
            mode=mode,
            seed=i + 215,
            require_packet=True,
        )
        stopped = await probe(c, transport=None, remove=key, **args)
        assert stopped["blocked"] and stopped["usage"] is None and not stopped["graded"]
        withheld += 1
        for remove in (None, "n1"):
            result = await probe(c, transport=Sink(None), remove=remove, **args)
            if not result["blocked"]:
                if remove is None:
                    complete += 1
                else:
                    irrelevant += 1
        extra = {"id": "e9", "kind": "source", "text": "仅存档的封面颜色记录。"}
        changed = {**c, "events": [*c["events"], extra]}
        r = await probe(changed, transport=None, remove="e9", **args)
        assert r["blocked"]
        overblocked += int(r["complete"])
    assert min(withheld, complete, irrelevant, overblocked) > 0
    print(mode, withheld, complete, irrelevant, overblocked)
