"""Import the optional SDK offline both at startup and on first use."""

from __future__ import annotations

import os
import sys
from collections import ChainMap
from threading import Lock

_startup_lock = Lock()
_loaded = None


def offline_sdk():
    """Never construct a provider client or fetch a price list during import."""
    global _loaded
    # LiteLLM normally loads .env in DEV and fetches its cost map at import.
    # OpenAI also captures the Azure AD token at module scope. Shadow these
    # lookups without copying secrets or changing the native process environment.
    with _startup_lock:
        if _loaded is not None and _loaded is sys.modules.get("litellm"):
            return _loaded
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
                raise ImportError("The gateway requires a local LiteLLM cost map")
            _loaded = litellm
            return litellm
        finally:
            os.environ = original  # noqa: B003


def warm_coach_sdk() -> None:
    offline_sdk()
