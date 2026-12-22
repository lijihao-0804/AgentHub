"""Freeze speech settings independently of the pinned parent Coach publication."""

from dataclasses import asdict
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from packages.core.canonical.json_hash import canonical_json_hash
from packages.voice.contracts import (
    ASR,
    EXPERT,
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
}
RESERVATION = Decimal("0.60")


@lru_cache(maxsize=1)
def voice_profile_hash() -> str:
    folder = Path(__file__).parent
    return canonical_json_hash(
        {
            "schema": "voice-c-v2",
            "models": [ASR, EXPERT, TTS, VOICE],
            "rates": PRICES,
            "limits": [MAX_INPUT_BYTES, MAX_OUTPUT_BYTES, MAX_SPEECH_CHARS],
            "source_sha256": {
                name: sha256((folder / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
                for name in (
                    "public_cards.py",
                    "interview_cards.py",
                    "policy.py",
                    "practice.py",
                    "brief.py",
                    "practice_turn.py",
                    "coaching_signals.py",
                    "lexicon.py",
                    "fact_guard.py",
                    "provider.py",
                    "runtime.py",
                    "contracts.py",
                )
            },
        }
    )


def estimate(usage: Usage, *, classifier: bool, expert: bool) -> Decimal | None:
    if (
        not usage.complete
        or not usage.asr_seconds
        or not usage.tts_characters
        or (expert and not (usage.expert_in and usage.expert_out))
        or (classifier and not (usage.classifier_in and usage.classifier_out))
    ):
        return None
    if any(
        type(v) is not int or not 0 <= v < 10**8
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
        )
        / 1_000_000
    )


if __name__ == "__main__":
    print(voice_profile_hash())
