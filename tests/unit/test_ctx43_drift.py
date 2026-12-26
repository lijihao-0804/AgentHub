import json

import pytest

from scripts import ctx43_drift as drift


@pytest.mark.asyncio
async def test_each_request_after_compression_cache_and_restart(monkeypatch):
    summaries = []
    final = []
    admit = drift.admit

    def record(messages, *, window, reserve):
        result = admit(messages, window=window, reserve=reserve)
        admitted = result[0]
        if reserve == drift.SUMMARY_OUTPUT:
            summaries.append(json.loads(admitted[-1]["content"])["events"])
        else:
            assert reserve == drift.RESERVE
            final.append([m["content"] for m in admitted])
        return result

    monkeypatch.setattr(drift, "admit", record)
    counts = await drift.probe()
    assert counts == {
        "provider_requests": 0,
        "forbidden_hits": 0,
        "missing_facts": 0,
        "chained_compressions": 6,
        "compressions": 8,
        "removed_events": 22,
        "cache_hits": 8,
        "restores": 2,
        "blocked_restores": 16,
        "blocked_cache_reads": 14,
        "corrections": 1,
        "withdrawals": 1,
        "role_switches": 1,
        "actor_switches": 1,
        "workspace_switches": 1,
        "final_requests": 18,
    }
    assert len(summaries) == 8
    assert len(final) == 18
    # The second and later projections must consume the preceding compressed
    # tail, never the full noisy prefix or a new independent history.
    for turn, rows in enumerate(summaries[:6], start=1):
        tools = [row["id"] for row in rows if row["kind"] == "tool"]
        prior = [] if turn == 1 else [f"e{199 + turn}", f"e{299 + turn}"]
        assert tools == prior + [f"e{100 + turn}", f"e{200 + turn}", f"e{300 + turn}"]

    original = {"双栏青竹", "附页海棠", "校对眉批"}
    corrected = {"单栏晚霞", "附页海棠", "校对眉批"}
    allowed = [
        original,  # first projection and hit
        original,
        original,  # plus restore
        corrected,
        {"单栏晚霞", "校对眉批"},
        {"单栏晚霞"},  # plus restore after role change
        {"另户紫藤"},
        {"另区银杏"},
    ]
    markers = set.union(*allowed)
    i = 0
    for turn, expected in enumerate(allowed, start=1):
        raw = json.dumps(summaries[turn - 1], ensure_ascii=False)
        assert {m for m in markers if m in raw} == expected
        copies = 3 if turn in (3, 6) else 2
        for request in final[i : i + copies]:
            body = "\n".join(request)
            assert {m for m in markers if m in body} == expected
            assert request == final[i]
            assert "石桥" not in body
            assert "[e42|policy]" in body
            if turn >= 4:
                assert "[e17|" not in body and "[e79|user]" in body
            if turn >= 5:
                assert "[e9|" not in body and "[e11|user]" in body
            if turn >= 6:
                assert "[e21|" not in body and "[e53|state]" in body
        i += copies
    assert i == len(final)


@pytest.mark.asyncio
async def test_leak_in_final_assembly_fails_even_with_clean_guard_selection(monkeypatch):
    render = drift.render

    def contaminated(events, question):
        messages = render(events, question)
        if any(row["id"] == "e11" for row in events):
            messages[-1]["content"] += "附页海棠"
        return messages

    monkeypatch.setattr(drift, "render", contaminated)
    with pytest.raises(ValueError, match="Unexpected facts at request boundary"):
        await drift.probe()


@pytest.mark.asyncio
async def test_compression_cannot_be_counted_when_the_projector_is_a_noop(monkeypatch):
    async def passthrough(public, **kwargs):
        return public["events"], None

    monkeypatch.setattr(drift, "project", passthrough)
    with pytest.raises(ValueError, match="successful extractive compression"):
        await drift.probe()
