"""Coordinator agent - role: supervisor.

Coordination strategy: **hierarchical delegation**. The coordinator is the only
node that decides which specialist runs next. Workers never call one another;
they write their results to shared state and hand control back. That keeps the
control flow in one auditable place and means adding a specialist does not
require touching the others.

Routing is deterministic on purpose. Delegation here is a control-flow decision
with a small, fully enumerable set of options, so a rule-based supervisor is
more reliable and cheaper than asking a model to pick - and it cannot be talked
into a different route by contract text. The coordinator also enforces the two
run-level limits: the cost budget and the revision cap.
"""

from __future__ import annotations

from typing import Any

from contract_audit.agents.base import agent_node, emit
from contract_audit.config import get_settings
from contract_audit.observability.logging import get_logger
from contract_audit.state import AgentRole, AuditState

log = get_logger("contract_audit.agents.coordinator")

# Every destination the supervisor may choose.
ROUTES = ("policy_research", "risk_analyst", "compliance_reviewer", "output_guardrail", "abort")


def decide_route(state: AuditState) -> str:
    """Pure routing function: state in, next worker out.

    Kept separate from the node so it can be unit-tested without running a graph.
    """
    settings = get_settings()

    if float(state.get("cost_usd", 0.0)) >= settings.budget_usd_per_run:
        return "abort"

    if not state.get("clauses"):
        return "abort"

    if not state.get("retrieved_policies") and state.get("status") != "research_complete":
        return "policy_research"

    if state.get("risk_report") is None:
        return "risk_analyst"

    verdict = state.get("review_verdict", "")
    if verdict == "revise" and int(state.get("revision_count", 0)) <= settings.max_revisions:
        return "risk_analyst"

    if not verdict:
        return "compliance_reviewer"

    return "output_guardrail"


@agent_node("coordinator")
def coordinator_agent(state: AuditState) -> dict[str, Any]:
    """Choose the next specialist and record the delegation."""
    settings = get_settings()
    route = decide_route(state)

    reason = {
        "policy_research": "no policies retrieved yet",
        "risk_analyst": (
            "revision requested by reviewer"
            if state.get("review_verdict") == "revise"
            else "policies retrieved, no report yet"
        ),
        "compliance_reviewer": "report awaiting quality review",
        "output_guardrail": "report approved, applying output guardrails",
        "abort": (
            "run budget exhausted"
            if float(state.get("cost_usd", 0.0)) >= settings.budget_usd_per_run
            else "no clauses available to audit"
        ),
    }[route]

    log.info(
        "coordinator_route",
        route=route,
        reason=reason,
        revision_count=state.get("revision_count", 0),
        cost_usd=round(float(state.get("cost_usd", 0.0)), 6),
        budget_usd=settings.budget_usd_per_run,
    )

    recipient = {
        "policy_research": AgentRole.POLICY_RESEARCH,
        "risk_analyst": AgentRole.RISK_ANALYST,
        "compliance_reviewer": AgentRole.COMPLIANCE_REVIEWER,
        "output_guardrail": AgentRole.GUARDRAIL,
        "abort": AgentRole.COORDINATOR,
    }[route]

    update: dict[str, Any] = {
        "next_agent": route,
        "status": f"delegating_to_{route}",
        "messages": [
            emit(
                AgentRole.COORDINATOR,
                recipient,
                "delegate",
                f"Delegating to {route}: {reason}.",
                route=route,
                reason=reason,
            )
        ],
    }

    if route == "abort":
        update["status"] = "aborted"
        update["errors"] = [f"run aborted by coordinator: {reason}"]

    return update
