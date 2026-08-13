"""Shared plumbing for the specialist agents.

Every agent is a graph node: a function from ``AuditState`` to a partial state
update. The ``agent_node`` decorator gives each one uniform timing, logging and
metrics without each agent re-implementing instrumentation.
"""

from __future__ import annotations

import functools
import time
from typing import Any, Callable

from langgraph.errors import GraphInterrupt

from contract_audit.observability import metrics
from contract_audit.observability.logging import bind_run, get_logger
from contract_audit.state import AgentMessage, AgentRole, AuditState, ToolCallRecord

log = get_logger("contract_audit.agents")

NodeFn = Callable[[AuditState], dict[str, Any]]


def emit(
    sender: AgentRole,
    recipient: AgentRole,
    intent: str,
    content: str,
    **payload: Any,
) -> AgentMessage:
    """Build one structured inter-agent message."""
    return AgentMessage(
        sender=sender,
        recipient=recipient,
        intent=intent,
        content=content,
        payload=payload,
    )


def tool_record(tool: str, *, status: str = "ok", latency_ms: float = 0.0, detail: str = "") -> ToolCallRecord:
    """Build a tool-call record and mirror it into Prometheus."""
    metrics.record_tool_call(tool=tool, status=status, latency_ms=latency_ms)
    return ToolCallRecord(
        tool=tool,
        status=status,  # type: ignore[arg-type]
        latency_ms=round(latency_ms, 2),
        detail=detail[:300],
    )


def agent_node(name: str) -> Callable[[NodeFn], NodeFn]:
    """Decorate a node function with timing, logging and latency metrics."""

    def decorator(fn: NodeFn) -> NodeFn:
        @functools.wraps(fn)
        def wrapper(state: AuditState) -> dict[str, Any]:
            started = time.perf_counter()
            # Bind the run's identity from the state itself. Callers that bind
            # once (a notebook, a script) would otherwise leak the first run's
            # thread_id onto every later run's log lines, mis-attributing the
            # audit trail - the opposite of what it exists for.
            bind_run(str(state.get("thread_id", "")), str(state.get("contract_uri", "")))
            log.info("node_enter", node=name, status=state.get("status", ""))
            try:
                with metrics.node_timer(name):
                    update = fn(state)
            except GraphInterrupt:
                # A human-approval pause is control flow, not a failure. Logging it
                # at error level would put every planned HITL suspension into the
                # error channel of our own monitoring.
                log.info(
                    "node_suspended",
                    node=name,
                    reason="interrupt() raised: awaiting human input",
                    latency_ms=round((time.perf_counter() - started) * 1000, 1),
                )
                raise
            except Exception as exc:
                elapsed = (time.perf_counter() - started) * 1000
                log.error(
                    "node_error",
                    node=name,
                    error=f"{type(exc).__name__}: {exc}"[:400],
                    latency_ms=round(elapsed, 1),
                )
                raise
            elapsed = (time.perf_counter() - started) * 1000
            log.info(
                "node_exit",
                node=name,
                latency_ms=round(elapsed, 1),
                keys=sorted(update.keys()),
            )
            return update

        return wrapper

    return decorator


def router_for(state: AuditState):
    """Build an LLM router carrying the run's *remaining* budget.

    A router cannot live in graph state - it holds live clients and would not
    survive checkpointing - so each node builds its own. Seeding it with the
    budget minus what the run has already spent keeps the cap run-level rather
    than per-node.
    """
    from contract_audit.config import get_settings
    from contract_audit.llm import LLMRouter

    settings = get_settings()
    remaining = max(0.0, settings.budget_usd_per_run - float(state.get("cost_usd", 0.0)))
    return LLMRouter(run_budget_usd=remaining)


def clause_digest(state: AuditState, *, limit: int = 12, chars: int = 450) -> str:
    """Render the contract's clauses compactly for a prompt.

    The id is labelled ``clause_id="2"`` rather than ``[clause 2]`` because
    models copy whatever label they are shown into the structured output, and
    the bare id is what downstream validation expects.
    """
    lines = []
    for clause in state.get("clauses", [])[:limit]:
        body = " ".join(clause.text.split())[:chars]
        lines.append(f'clause_id="{clause.clause_id}" | {clause.heading}\n{body}')
    return "\n\n".join(lines)


def clause_id_list(state: AuditState, *, limit: int = 12) -> str:
    """The exact set of ids a model is permitted to reference."""
    return ", ".join(f'"{c.clause_id}"' for c in state.get("clauses", [])[:limit])


def policy_digest(state: AuditState, *, limit: int = 10, chars: int = 380) -> str:
    """Render retrieved policies compactly for a prompt."""
    lines = []
    seen: set[tuple[str, str]] = set()
    for hit in state.get("retrieved_policies", []):
        key = (hit.policy_id, hit.clause_id)
        if key in seen:
            continue
        seen.add(key)
        excerpt = " ".join(hit.excerpt.split())[:chars]
        lines.append(
            f"[{hit.policy_id}] {hit.title} (matched clause {hit.clause_id or 'n/a'})\n{excerpt}"
        )
        if len(lines) >= limit:
            break
    return "\n\n".join(lines)
