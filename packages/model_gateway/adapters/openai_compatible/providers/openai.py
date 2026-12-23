"""Chat Completions reasoning effort is model-specific."""

_EFFORT = frozenset({"o3", "o3-mini", "o4-mini", "gpt-5", "gpt-5-mini", "gpt-5-nano"})
_WITH_NONE = frozenset({"gpt-5.1", "gpt-5.2"})


def openai_modes(model: str, base_url: str | None) -> dict[str, dict[str, str]]:
    if base_url not in (None, "https://api.openai.com/v1", "https://api.openai.com/v1/"):
        return {}
    if model not in _EFFORT and model not in _WITH_NONE:
        return {}
    modes = {effort: {"reasoning_effort": effort} for effort in ("low", "high")}
    if model in _WITH_NONE:
        modes["off"] = {"reasoning_effort": "none"}
    return modes
