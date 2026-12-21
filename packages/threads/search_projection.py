"""One excerpt contract for thread search, stored hits and live model admission."""

MAX_HIT_INPUT = 300
MAX_HIT_OUTPUT = 800


def _excerpt(text_value: str, limit: int) -> str:
    text_value = (text_value or "").strip()
    if len(text_value) <= limit:
        return text_value
    return text_value[: limit - 1] + "…"


def history_excerpts(question: str, answer: str) -> tuple[str, str]:
    return _excerpt(question, MAX_HIT_INPUT), _excerpt(answer, MAX_HIT_OUTPUT)
