"""Offline imports for the dedicated Coach process, before serving requests."""

from __future__ import annotations

import os
from collections import ChainMap
from threading import Lock

_startup_lock = Lock()


def warm_coach_sdk() -> None:
    """Run synchronously during startup only. Never construct a provider client."""
    # LiteLLM normally loads .env in DEV and fetches its cost map at import.
    # OpenAI also captures the Azure AD token at module scope. Shadow these
    # lookups without copying secrets or changing the native process environment.
    with _startup_lock:
        original = os.environ
        try:
            os.environ = ChainMap(  # type: ignore[assignment]  # noqa: B003
                {
                    "LITELLM_MODE": "PRODUCTION",
                    "LITELLM_LOCAL_MODEL_COST_MAP": "true",
                    "AZURE_OPENAI_AD_TOKEN": "",
                },
                original,
            )
            import litellm
            from litellm.litellm_core_utils.get_model_cost_map import get_model_cost_map_source_info
            from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler  # noqa: F401
            from openai import AsyncOpenAI  # noqa: F401

            if not litellm.model_cost or get_model_cost_map_source_info()["source"] != "local":
                raise RuntimeError("Coach requires a local LiteLLM cost map")
        finally:
            os.environ = original  # noqa: B003
