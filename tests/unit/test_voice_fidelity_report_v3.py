"""Diagnostics must not change old scores, expose text or accept swapped files."""

import json

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from scripts.voice_fidelity_report import _summarize


def test_fidelity_uses_bound_synthetic_pairs_and_returns_counts_only(tmp_path):
    marker = "合成标记"
    receipt = dict(
        id="a1",
        question=marker + "三零四",
        transcript=marker + "304",
        answer="不超过十次",
        listened="不少于10次",
    )
    folder = tmp_path.resolve()
    (folder / "a1").mkdir()
    path = folder / "a1/result.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    data = {"a1": {"outcome": "SUCCEEDED", "sha": canonical_json_hash(receipt)}}
    counts = _summarize(data, folder)
    assert counts["asr"]["number_notation_only"] == 1
    assert counts["asr"]["number_value_changed"] == 0
    assert counts["tts"]["bound_changed"] == 1
    assert marker not in repr(counts)
    data["a1"]["outcome"] = "FAILED"
    assert _summarize(data, folder)["tts"]["pairs"] == 0
    path.write_text(json.dumps({**receipt, "answer": "十天"}), encoding="utf-8")
    with pytest.raises(ValueError):
        _summarize(data, folder)
    with pytest.raises(ValueError):
        _summarize({"../a1": data["a1"]}, folder)
