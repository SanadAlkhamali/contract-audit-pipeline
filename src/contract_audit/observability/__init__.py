"""Logs, metrics and tracing for the contract audit pipeline.

Three signals, matching the course's observability model:

* **Logs**    - ``logging.py``, structured JSON lines to ``logs/agent.jsonl``
* **Metrics** - ``metrics.py``, Prometheus counters and histograms at ``/metrics``
* **Traces**  - ``tracing.py``, optional LangSmith export when a key is present
"""

from contract_audit.observability import metrics
from contract_audit.observability.logging import (
    bind_run,
    clear_run,
    configure_logging,
    get_logger,
)
from contract_audit.observability.tracing import configure_tracing

__all__ = [
    "bind_run",
    "clear_run",
    "configure_logging",
    "configure_tracing",
    "get_logger",
    "metrics",
]
