"""The durable metrics surface must stay smaller than the transient provider result."""

from decimal import Decimal

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.voice.ledger import VoiceLedger, safe_metrics


def test_voice_flat_allowlist():
    fields = dict(
        intent="tech",
        reference_intent="control",
        expert_called=True,
        classifier_called=False,
        script_matched=False,
        usage_complete=True,
        fact_pass=False,
        interview_mode="project",
        project_probe_pass=True,
        evidence_count=2,
        input_bytes=123,
        output_bytes=42,
        asr_final_ms=0,
        routing_ms=1.2,
        expert_first_token_ms=2,
        tts_first_audio_ms=3,
        server_audio_ms=4,
        first_sound_ms=5,
        local_silence_ms=6,
        elapsed_ms=7.5,
        asr_seconds=1,
        tts_characters=5,
        expert_in=6,
        expert_out=3,
        classifier_in=4,
        classifier_out=5,
        failure_code="revoked",
    )
    assert (
        safe_metrics({**fields, "transcript": "private", "key": "secret", "audio": [0, 1]})
        == fields
    )
    assert (
        safe_metrics(
            dict(
                intent=["tech"],
                reference_intent="question",
                usage_complete=1,
                input_bytes=True,
                expert_in=-1,
                expert_out=1.5,
                script_matched="yes",
                fact_pass=None,
                failure_code="provider detail",
                first_sound_ms=float("nan"),
                elapsed_ms=float("inf"),
                local_silence_ms=-0.1,
                routing_ms=True,
                tts_characters={"text": "private"},
            )
        )
        == {}
    )


@pytest.mark.parametrize(
    "failure",
    [
        "protocol",
        "upstream",
        "timeout",
        "forbidden",
        "disconnect",
        "revoked",
        "cancelled",
        "internal",
        "setup",
    ],
)
def test_voice_failure_codes(failure):
    assert safe_metrics({"failure_code": failure}) == {"failure_code": failure}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-0.00001", "1e30"])
async def test_bad_estimate_rejected_before_database(bad):
    from uuid import uuid4

    with pytest.raises(AgentHubError) as exc:
        await VoiceLedger(None).finish(
            uuid4(), status="SUCCEEDED", metrics={}, estimated_cny=Decimal(bad)
        )
    assert exc.value.status_code == 422
