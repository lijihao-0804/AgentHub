"""Freeze speech settings independently of the pinned parent Coach publication."""

from dataclasses import asdict
from decimal import Decimal

from packages.core.canonical.json_hash import canonical_json_hash
from packages.voice.contracts import (
    ASR,
    EXPERT,
    FOREGROUND,
    MAX_INPUT_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_SPEECH_CHARS,
    TTS,
    VOICE,
    Usage,
)

# Beijing upper (peak, uncached) list prices, CNY. Never interpret estimates as invoices.
PRICES = {
    "asr_second": "0.00033",
    "tts_character": "0.0001",
    "input_million": "2",
    "output_million": "8",
    # Beijing, first input tier only. https://help.aliyun.com/zh/model-studio/qwen-flash
    "foreground_input_million": "0.15",
    "foreground_output_million": "1.5",
}
RESERVATION = Decimal("0.60")
FOREGROUND_TIER = 128_000
MAX_PROMPT_BYTES = 32_768
MAX_GENERATION_TOKENS = 2048
POLICY_VERSION = "voice-c-v7"


def voice_profile_hash() -> str:
    # Bump POLICY_VERSION for semantic changes. Source provenance belongs to
    # the build, not a per-worker dependency on readable Python source files.
    return canonical_json_hash(
        {
            "schema": POLICY_VERSION,
            "models": [ASR, EXPERT, FOREGROUND, TTS, VOICE],
            "rates": PRICES,
            "limits": [
                MAX_INPUT_BYTES,
                MAX_OUTPUT_BYTES,
                MAX_SPEECH_CHARS,
                MAX_PROMPT_BYTES,
                MAX_GENERATION_TOKENS,
                FOREGROUND_TIER,
                str(RESERVATION),
            ],
        }
    )


def estimate(
    usage: Usage, *, classifier: bool, expert: bool, foreground: bool = False
) -> Decimal | None:
    if (
        usage.complete is not True
        or not usage.asr_seconds
        or not usage.tts_characters
        or (expert and not (usage.expert_in and usage.expert_out))
        or (classifier and not (usage.classifier_in and usage.classifier_out))
        or (
            (foreground or usage.foreground_in or usage.foreground_out)
            and not (usage.foreground_in and usage.foreground_out)
        )
    ):
        return None
    if type(usage.foreground_in) is not int or usage.foreground_in > FOREGROUND_TIER:
        return None
    return observed_cost(usage)


def observed_cost(usage: Usage) -> Decimal | None:
    """Known components only. An unpriced tier cannot release a reservation."""
    if any(
        type(v) is not int or not 0 <= v < 2**40
        for k, v in asdict(usage).items()
        if k != "complete"
    ):
        return None
    return (
        usage.asr_seconds * Decimal(PRICES["asr_second"])
        + usage.tts_characters * Decimal(PRICES["tts_character"])
        + (
            (usage.expert_in + usage.classifier_in) * Decimal(PRICES["input_million"])
            + (usage.expert_out + usage.classifier_out) * Decimal(PRICES["output_million"])
            + (
                usage.foreground_in * Decimal(PRICES["foreground_input_million"])
                + usage.foreground_out * Decimal(PRICES["foreground_output_million"])
                if usage.foreground_in <= FOREGROUND_TIER
                else Decimal(0)
            )
        )
        / 1_000_000
    )


if __name__ == "__main__":
    print(voice_profile_hash())
