"""The deployment limit must fail closed even for a misconfigured environment."""

from decimal import Decimal

import pytest

from apps.api.voice_service import lifetime_cap
from packages.core.errors.exceptions import AgentHubError
from packages.voice.ledger import safe_metrics


@pytest.mark.parametrize(
    "key,max_ms", [("endpoint_ms", 10000), ("first_sound_ms", 120000), ("local_silence_ms", 5000)]
)
def test_projection_rechecks_client_limits(key, max_ms):
    assert safe_metrics({key: max_ms}) == {key: max_ms}
    for invalid in (True, max_ms + 1, 1.0, "0"):
        assert not safe_metrics({key: invalid})


@pytest.mark.parametrize("bad", ["", "NaN", "inf", "-3", "50.1", "0.59", "free"])
def test_invalid_service_limit(monkeypatch, bad):
    monkeypatch.setenv("AGENTHUB_VOICE_TOTAL_CNY", bad)
    with pytest.raises(AgentHubError):
        lifetime_cap()


def test_global_limit_opt_in(monkeypatch):
    monkeypatch.delenv("AGENTHUB_VOICE_TOTAL_CNY", raising=False)
    assert lifetime_cap() is None
    monkeypatch.setenv("AGENTHUB_VOICE_TOTAL_CNY", "15.55")
    assert lifetime_cap() == Decimal("15.55")
