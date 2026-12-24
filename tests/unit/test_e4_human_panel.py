"""Synthetic stand-ins only. No public corpus, service or live budget needed."""

import json

import pytest

from scripts import eval4_human_panel as panel
from scripts.eval4_gateway import IncompleteAttempt


def _samples():
    return [
        dict(
            uid=f"private-{i}#row",
            label_counter={"e": 90 if i < 20 else 55, "n": 10 if i < 20 else 45},
            example={
                "premise": "A test sentence " + chr(97 + i // 26) + chr(97 + i % 26) + ".",
                "hypothesis": "A test example.",
                "label": "omitted",
            },
        )
        for i in range(40)
    ]


def test_bound_source_and_fixed_slices(tmp_path):
    path = tmp_path / "fake.jsonl"
    path.write_text("{}", encoding="utf8")
    with pytest.raises(ValueError, match="Unverified"):
        panel.read_panel(path)
    samples = _samples()
    assert panel._select(samples) == panel._select(list(reversed(samples)))
    samples[0]["example"]["premise"] = "private@example.com"
    with pytest.raises(ValueError, match="incomplete"):
        panel._select(samples)
    samples[1]["label_counter"]["e"] = True
    with pytest.raises(ValueError, match="Invalid"):
        panel._select(samples)


@pytest.mark.asyncio
async def test_no_labels_in_prompt_no_content_in_report(monkeypatch, tmp_path):
    items = panel._select(_samples())
    monkeypatch.setattr(panel, "read_panel", lambda _: items)
    calls = set()

    class Gateway:
        async def ask(self, identity, system, content, *, max_tokens, thinking):
            assert identity not in calls
            calls.add(identity)
            assert set(json.loads(content)) == {"premise", "hypothesis"}
            assert system in panel.PROMPTS.values() and not thinking and max_tokens == 32
            assert "private" not in content and "omitted" not in content
            if len(calls) == 1:
                raise IncompleteAttempt()
            return {"text": "long invalid output" if len(calls) == 2 else "PASS"}

    with pytest.raises(ValueError, match="identity"):
        await panel.evaluate_panel(Gateway(), tmp_path, " ")
    report = await panel.evaluate_panel(Gateway(), tmp_path, "test-id")
    assert len(calls) == 80
    assert report["paired"]["tied_or_unpaired"] == 2
    assert sum(v["overall"]["majority"]["paired"] for v in report["arms"].values()) == 78
    assert not any(
        s in json.dumps(report) for s in ("private", "A test", "invalid output", "test-id")
    )
