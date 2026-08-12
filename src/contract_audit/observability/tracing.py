"""Optional distributed tracing via LangSmith.

Tracing is a bonus tier, not a dependency. When ``LANGCHAIN_API_KEY`` is set and
``LANGCHAIN_TRACING_V2`` is true, LangChain/LangGraph export traces automatically
once the environment is configured. When the key is absent, this module is a
no-op and every run proceeds identically - the JSON logs and Prometheus metrics
remain the primary evidence trail.
"""

from __future__ import annotations

import os

from contract_audit.config import get_settings
from contract_audit.observability.logging import get_logger

log = get_logger("contract_audit.observability.tracing")


def configure_tracing() -> bool:
    """Enable LangSmith tracing when credentials are present.

    Returns True when tracing is active.
    """
    settings = get_settings()

    if not (settings.langchain_tracing_v2 and settings.langchain_api_key):
        log.info(
            "tracing_disabled",
            reason="LANGCHAIN_API_KEY not configured",
            note="structured logs and Prometheus metrics remain active",
        )
        return False

    os.environ["LANGCHAIN_TRACING_V2"] = "true"
    os.environ["LANGCHAIN_API_KEY"] = settings.langchain_api_key
    os.environ["LANGCHAIN_PROJECT"] = settings.langchain_project
    log.info("tracing_enabled", backend="langsmith", project=settings.langchain_project)
    return True
