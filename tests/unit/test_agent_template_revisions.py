"""Draft pinning is separate from immutable published runtime specifications."""

import json
from dataclasses import replace

import pytest

from packages.agent_templates import AgentTemplate, get_template, list_templates, registry
from packages.core.errors.exceptions import AgentHubError

# Review prompt, tool, routing and policy changes explicitly on each upgrade.
PINS = {
    "research": "8aab8c45d94efb1d7f0850db52ceea32bf1794102aa4c5cf185fc8181632f9a6",
    "incident": "6cf45392abb4456f979997967d7486ebe44d5a559ba22af25e6c21a85e51d5eb",
    "data_analyst": "20412388c61bd0cfcd3ce8a9435ecaf2268fec00ef7c2546aa7cd25f61cd5b00",
    "support": "c3b8a378339df7af40e0cd70de993b2f0ffe58625376e39bacb0b55b1cd94052",
}


def test_registry_draft_revisions() -> None:
    assert {t.key: t.revision for t in list_templates()} == PINS


@pytest.mark.parametrize(("key", "revision"), PINS.items())
def test_upgrade_and_rollback_are_explicit(monkeypatch, key, revision):
    original = get_template(key, expected_revision=revision)
    retained = json.dumps(original.snapshot())
    updated = replace(original, system_prompt="new draft", tool_hints=("new_tool",))
    monkeypatch.setitem(registry._TEMPLATES, key, updated)
    assert get_template(key) == updated
    with pytest.raises(AgentHubError) as error:
        get_template(key, expected_revision=revision)
    assert error.value.status_code == 409
    monkeypatch.delitem(registry._TEMPLATES, key)
    restored = AgentTemplate.restore(json.loads(retained), key=key, expected_revision=revision)
    assert restored == original
    assert restored.snapshot() == json.loads(retained)
    with pytest.raises(ValueError):
        AgentTemplate.restore(json.loads(retained), key="other", expected_revision=revision)


@pytest.mark.parametrize(
    "field",
    [
        "system_prompt",
        "query_rewrite",
        "analysis_answer_policy",
        "thread_kind",
        "tool_hints",
        "unknown",
    ],
)
def test_corrupt_draft_never_falls_forward_to_current_template(field):
    template = get_template("support")
    altered = json.loads(json.dumps(template.snapshot()))
    altered["draft"][field] = ["unbound"] if field == "tool_hints" else "changed"
    with pytest.raises(ValueError):
        AgentTemplate.restore(altered, key=template.key, expected_revision=template.revision)
    assert template.revision == PINS["support"]
