"""Structured JSON logging.

Every node entry/exit, tool call, guardrail decision and LLM call emits one JSON
line to ``logs/agent.jsonl``. This file is the raw evidence trail: it is what
makes "which tool did the agent call, how long did it take, what did it cost"
answerable after the run, rather than print statements scrolling past.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any

import structlog

from contract_audit.config import get_settings

_CONFIGURED = False

# Libraries that are chatty at INFO and add nothing to the audit trail.
_NOISY_LOGGERS = ("httpx", "httpcore", "urllib3", "chromadb", "openai", "groq", "botocore", "boto3")


class _OwnRecordsOnly(logging.Filter):
    """Admit only this application's records, so the JSONL file stays parseable."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name.startswith("contract_audit")


def configure_logging(*, console: bool | None = None) -> None:
    """Configure structlog to write JSON lines to file and readable logs to stdout.

    ``console=None`` consults ``LOG_CONSOLE`` (default on). The environment
    variable exists because module-level ``get_logger`` calls configure logging
    as a side effect of import, which can happen before a caller gets the chance
    to ask for a quiet console - the notebook and its subprocesses need their
    stdout to carry evidence, not log lines.

    Passing ``console`` explicitly always reconfigures, so a late caller can
    still override an earlier implicit setup.
    """
    global _CONFIGURED
    explicit = console is not None
    if _CONFIGURED and not explicit:
        return

    if console is None:
        console = os.getenv("LOG_CONSOLE", "1").lower() not in {"0", "false", "no"}

    settings = get_settings()
    settings.ensure_dirs()

    # File sink: one JSON object per line, machine-readable.
    file_handler = logging.FileHandler(settings.log_file, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("%(message)s"))
    # Only our own structlog records are JSON. Third-party libraries (httpx,
    # chromadb, urllib3) log plain text through the root logger, and letting
    # those into the file would break every consumer that parses it as JSONL.
    file_handler.addFilter(_OwnRecordsOnly())

    handlers: list[logging.Handler] = [file_handler]
    if console:
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(logging.Formatter("%(message)s"))
        handlers.append(stream)

    logging.basicConfig(handlers=handlers, level=logging.INFO, force=True)

    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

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
