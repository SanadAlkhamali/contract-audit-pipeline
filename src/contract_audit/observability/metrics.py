"""Prometheus metrics.

These are the numbers an operator watches in production: what the agents are
doing, how long each node takes, what it costs, how often guardrails fire, and
how often the LLM tier degrades. Exposed at ``GET /metrics`` and scraped by the
Prometheus container in docker-compose.

Metric names follow Prometheus convention (``_total`` for counters, base units
for histograms). Every recorder is defensive: instrumentation must never be the
reason an audit fails.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Iterator

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

# A dedicated registry keeps repeated imports (tests, notebook re-runs) from
# colliding with the global default registry.
REGISTRY = CollectorRegistry()

AGENT_RUNS = Counter(
    "agent_runs_total",
    "Audit runs by terminal outcome.",
    ["outcome"],
    registry=REGISTRY,
)

NODE_LATENCY = Histogram(
    "agent_node_latency_seconds",
    "Wall-clock time spent inside each graph node.",
    ["node"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
    registry=REGISTRY,
)

TOOL_CALLS = Counter(
    "agent_tool_calls_total",
    "Real tool invocations by tool and status.",
    ["tool", "status"],
    registry=REGISTRY,
)

TOOL_LATENCY = Histogram(
    "agent_tool_latency_seconds",
    "Tool invocation latency.",
    ["tool"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
    registry=REGISTRY,
)

LLM_CALLS = Counter(
    "agent_llm_calls_total",
    "LLM requests by model and serving tier (primary/fallback/offline).",
    ["model", "tier"],
    registry=REGISTRY,
)

LLM_FAILURES = Counter(
    "agent_llm_failures_total",
    "LLM request failures by model and error reason.",
    ["model", "reason"],
    registry=REGISTRY,
)

LLM_COST = Counter(
    "agent_llm_cost_usd_total",
    "Cumulative LLM spend in USD, derived from token usage.",
    ["model"],
    registry=REGISTRY,
)

LLM_TOKENS = Counter(
    "agent_llm_tokens_total",
    "Token consumption by model and direction.",
    ["model", "direction"],
    registry=REGISTRY,
)

LLM_LATENCY = Histogram(
    "agent_llm_latency_seconds",
    "LLM request latency by model.",
    ["model"],
    buckets=(0.25, 0.5, 1, 2, 4, 8, 16, 32, 64),
    registry=REGISTRY,
)

GUARDRAIL_EVENTS = Counter(
    "agent_guardrail_events_total",
    "Guardrail decisions by guardrail, action and threat type.",
    ["guardrail", "action", "threat_type"],
    registry=REGISTRY,
)

GUARDRAIL_BLOCKS = Counter(
    "agent_guardrail_blocks_total",
    "Guardrail blocks by threat type. The security headline metric.",
    ["type"],
    registry=REGISTRY,
)

HITL_PAUSES = Counter(
    "agent_hitl_pauses_total",
    "Times the graph paused for human approval.",
    registry=REGISTRY,
)

HITL_DECISIONS = Counter(
    "agent_hitl_decisions_total",
    "Human approval outcomes.",
    ["decision"],
    registry=REGISTRY,
)

REVISION_LOOPS = Counter(
    "agent_revision_loops_total",
    "Reflexion revision iterations triggered by the reviewer agent.",
    registry=REGISTRY,
)

ACTIVE_RUNS = Gauge(
    "agent_active_runs",
    "Audit runs currently in flight.",
    registry=REGISTRY,
)

RUN_COST = Histogram(
    "agent_run_cost_usd",
    "Total LLM spend per completed audit run.",
    buckets=(0.0001, 0.0005, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5),
    registry=REGISTRY,
)

RUN_LATENCY = Histogram(
    "agent_run_latency_seconds",
    "End-to-end audit run duration.",
    buckets=(1, 2.5, 5, 10, 20, 40, 80, 160),
    registry=REGISTRY,
)


# --------------------------------------------------------------------------
# Recorders
# --------------------------------------------------------------------------


def record_llm_call(
    *,
    model: str,
    tier: str,
    cost_usd: float = 0.0,
    latency_ms: float = 0.0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
) -> None:
    try:
        LLM_CALLS.labels(model=model, tier=tier or "unknown").inc()
        if cost_usd:
            LLM_COST.labels(model=model).inc(cost_usd)
        if prompt_tokens:
            LLM_TOKENS.labels(model=model, direction="prompt").inc(prompt_tokens)
        if completion_tokens:
            LLM_TOKENS.labels(model=model, direction="completion").inc(completion_tokens)
        if latency_ms:
            LLM_LATENCY.labels(model=model).observe(latency_ms / 1000.0)
    except Exception:  # pragma: no cover
        pass


def record_llm_failure(*, model: str, reason: str) -> None:
    try:
        LLM_FAILURES.labels(model=model, reason=reason[:60]).inc()
    except Exception:  # pragma: no cover
        pass


def record_guardrail(*, guardrail: str, action: str, threat_type: str = "") -> None:
    try:
        GUARDRAIL_EVENTS.labels(
            guardrail=guardrail, action=action, threat_type=threat_type or "none"
        ).inc()
        if action == "block":
            GUARDRAIL_BLOCKS.labels(type=threat_type or "unspecified").inc()
    except Exception:  # pragma: no cover
        pass


def record_tool_call(*, tool: str, status: str, latency_ms: float = 0.0) -> None:
    try:
        TOOL_CALLS.labels(tool=tool, status=status).inc()
        if latency_ms:
            TOOL_LATENCY.labels(tool=tool).observe(latency_ms / 1000.0)
    except Exception:  # pragma: no cover
        pass


def record_run(*, outcome: str, cost_usd: float = 0.0, latency_ms: float = 0.0) -> None:
    try:
        AGENT_RUNS.labels(outcome=outcome).inc()
        if cost_usd:
            RUN_COST.observe(cost_usd)
        if latency_ms:
            RUN_LATENCY.observe(latency_ms / 1000.0)
    except Exception:  # pragma: no cover
        pass


def record_hitl_pause() -> None:
    try:
        HITL_PAUSES.inc()
    except Exception:  # pragma: no cover
        pass


def record_hitl_decision(decision: str) -> None:
    try:
        HITL_DECISIONS.labels(decision=decision).inc()
    except Exception:  # pragma: no cover
        pass


def record_revision_loop() -> None:
    try:
        REVISION_LOOPS.inc()
    except Exception:  # pragma: no cover
        pass


@contextmanager
def node_timer(node: str) -> Iterator[None]:
    """Time a graph node and record the observation."""
    started = time.perf_counter()
    try:
        yield
    finally:
        try:
            NODE_LATENCY.labels(node=node).observe(time.perf_counter() - started)
        except Exception:  # pragma: no cover
            pass


@contextmanager
def tool_timer(tool: str) -> Iterator[None]:
    """Time a tool call and record success or failure automatically."""
    started = time.perf_counter()
    status = "ok"
    try:
        yield
    except Exception:
        status = "error"
        raise
    finally:
        record_tool_call(
            tool=tool, status=status, latency_ms=(time.perf_counter() - started) * 1000
        )


def render() -> bytes:
    """Render the registry in Prometheus text exposition format."""
    return generate_latest(REGISTRY)


def snapshot() -> dict[str, float]:
    """Flat name->value view of every counter/gauge sample, for notebooks and tests."""
    values: dict[str, float] = {}
    for metric in REGISTRY.collect():
        for sample in metric.samples:
            if sample.name.endswith(("_bucket", "_created")):
                continue
            labels = ",".join(f"{k}={v}" for k, v in sorted(sample.labels.items()))
            key = f"{sample.name}{{{labels}}}" if labels else sample.name
            values[key] = sample.value
    return values
