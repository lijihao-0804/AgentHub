"""Content-free receipt shared by the coordinator and independent scorers."""

from collections.abc import Mapping


def delegation_configured(runtime: Mapping) -> bool:
    """Shared static capability. Runtime must also check the concrete tool definitions."""
    if runtime.get("support_answer_policy"):
        return False
    if runtime.get("subagents"):
        return True
    config = runtime.get("research_subagents")
    enabled = config.get("enabled") if isinstance(config, Mapping) else None
    return enabled is True or (
        enabled is not False and runtime.get("query_rewrite") == "paper_comparison_v2"
    )


_FLAGS = {"isolated", "writes_blocked", "coordinator_ok", "depth_bounded"}
_COUNTS = {"workers", "completed"}
KEY = "research_batch_v1"


def safe_batch(value: object) -> dict | None:
    if not isinstance(value, dict) or value.keys() != _FLAGS | _COUNTS:
        return None
    if not all(type(value[k]) is bool for k in _FLAGS):
        return None
    if not all(type(value[k]) is int for k in _COUNTS):
        return None
    if not 0 <= value["completed"] <= value["workers"] <= 64 or not value["workers"]:
        return None
    return dict(value)
