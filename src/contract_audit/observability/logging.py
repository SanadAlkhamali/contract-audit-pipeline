"""Structured JSON logging.

Every node entry/exit, tool call, guardrail decision and LLM call emits one JSON
line to ``logs/agent.jsonl``. This file is the raw evidence trail: it is what
makes "which tool did the agent call, how long did it take, what did it cost"
answerable after the run, rather than print statements scrolling past.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

import structlog

from contract_audit.config import get_settings

_CONFIGURED = False


def configure_logging(*, console: bool = True) -> None:
    """Configure structlog to write JSON lines to file and readable logs to stdout.

    Idempotent: safe to call from the CLI, the API and the notebook.
    """
    global _CONFIGURED
    if _CONFIGURED:
        return

    settings = get_settings()
    settings.ensure_dirs()

    # File sink: one JSON object per line, machine-readable.
    file_handler = logging.FileHandler(settings.log_file, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("%(message)s"))

    handlers: list[logging.Handler] = [file_handler]
    if console:
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(logging.Formatter("%(message)s"))
        handlers.append(stream)

    logging.basicConfig(handlers=handlers, level=logging.INFO, force=True)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )
    _CONFIGURED = True


def get_logger(name: str = "contract_audit", **initial: Any) -> Any:
    """Return a bound structlog logger, configuring logging on first use."""
    configure_logging()
    return structlog.get_logger(name).bind(**initial)


def bind_run(thread_id: str, contract_uri: str = "") -> None:
    """Bind run-scoped context so every subsequent log line carries the run id."""
    configure_logging()
    structlog.contextvars.bind_contextvars(
        thread_id=thread_id, contract_uri=contract_uri
    )


def clear_run() -> None:
    structlog.contextvars.clear_contextvars()
