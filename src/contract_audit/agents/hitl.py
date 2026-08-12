"""Human-in-the-loop approval.

``human_approval_node`` calls LangGraph's ``interrupt()``, which suspends the
graph mid-run. The state at that moment is written to the SQLite checkpointer,
so the process can exit - or crash - and the run resumes later, in a different
process, on a different day, from exactly where it stopped.

Resuming supplies the decision:

    graph.invoke(Command(resume={"decision": "approve", "reviewer": "..."}), config)

Policy decides who needs a human at all: contracts assessed HIGH or CRITICAL may
never auto-approve (POL rules enforced in ``RiskReport.requires_human_approval``),
while LOW and MEDIUM contracts take the auto-approval path so reviewers' attention
goes where the risk is.
"""

from __future__ import annotations

from typing import Any

from langgraph.types import interrupt

from contract_audit.agents.base import agent_node, emit
from contract_audit.observability import metrics
from contract_audit.observability.logging import get_logger
from contract_audit.state import (
    AgentRole,
    ApprovalDecision,
    AuditState,
    RiskReport,
)

log = get_logger("contract_audit.agents.hitl")


def build_approval_request(state: AuditState) -> dict[str, Any]:
    """The payload a human reviewer sees when the graph pauses.

    Contains only guardrail-masked content: the output guardrail has already run
    by this point, so no unmasked personal data reaches the approval screen.
    """
    report: RiskReport = state["risk_report"]  # type: ignore[assignment]
    return {
        "action_required": "approve_or_reject_contract_audit",
        "thread_id": state.get("thread_id", ""),
        "contract_id": report.contract_id,
        "contract_uri": state.get("contract_uri", ""),
        "vendor_name": report.vendor_name,
        "overall_risk": report.overall_risk.value,
        "summary": report.summary,
        "revisions": int(state.get("revision_count", 0)),
        "findings": [
            {
                "clause_id": finding.clause_id,
                "risk_level": finding.risk_level.value,
                "issue": finding.issue,
                "policy_citations": finding.policy_citations,
                "recommendation": finding.recommendation,
            }
            for finding in report.findings
        ],
        "guardrail_events": [
            {
                "guardrail": event.guardrail,
                "action": event.action.value,
                "detail": event.detail,
            }
            for event in state.get("guardrail_events", [])
        ],
        "cost_usd": round(float(state.get("cost_usd", 0.0)), 6),
        "llm_calls": int(state.get("llm_calls", 0)),
        "respond_with": {
            "decision": "approve | reject",
            "reviewer": "your name",
            "note": "optional justification",
        },
    }


@agent_node("human_approval")
def human_approval_node(state: AuditState) -> dict[str, Any]:
    """Pause the graph and wait for a human decision.

    On the first pass ``interrupt()`` raises, suspending the run after the
    checkpoint is written. When the graph is resumed with a ``Command(resume=...)``
    this same node re-executes and ``interrupt()`` returns that payload.
    """
    report: RiskReport | None = state.get("risk_report")
    if report is None:
        return {
            "status": "approval_skipped",
            "errors": ["human approval requested with no report"],
        }

    log.info(
        "hitl_pause",
        contract_id=report.contract_id,
        overall_risk=report.overall_risk.value,
        findings=len(report.findings),
        reason="risk at or above HIGH requires human sign-off",
    )
    metrics.record_hitl_pause()

    # Suspends here on the first pass; returns the resume payload on the second.
    response = interrupt(build_approval_request(state))

    decision = _coerce_decision(response)
    metrics.record_hitl_decision(decision.decision)
    log.info(
        "hitl_decision",
        decision=decision.decision,
        reviewer=decision.reviewer,
        note=decision.note[:200],
        contract_id=report.contract_id,
    )

    return {
        "approval_decision": decision,
        "awaiting_approval": False,
        "status": f"human_{decision.decision}",
        "messages": [
            emit(
                AgentRole.HUMAN,
                AgentRole.AUDIT_LEDGER if decision.decision == "approve" else AgentRole.COORDINATOR,
                "decision",
                f"Human reviewer {decision.reviewer} {decision.decision}d the audit"
                + (f": {decision.note}" if decision.note else "."),
                decision=decision.decision,
                reviewer=decision.reviewer,
            )
        ],
    }


@agent_node("auto_approve")
def auto_approve_node(state: AuditState) -> dict[str, Any]:
    """Approve low-risk contracts without a human, and record that it happened.

    This path is only reachable for reports below HIGH; the conditional edge
    that guards it consults ``RiskReport.requires_human_approval``.
    """
    report: RiskReport | None = state.get("risk_report")
    overall = report.overall_risk.value if report else "UNKNOWN"

    decision = ApprovalDecision(
        decision="approve",
        reviewer="system:auto-approval",
        note=(
            f"Auto-approved under the approval policy: overall risk {overall} is below "
            f"the HIGH threshold that mandates human sign-off."
        ),
    )
    metrics.record_hitl_decision("auto_approve")
    log.info("auto_approved", overall_risk=overall, contract_id=getattr(report, "contract_id", ""))

    return {
        "approval_decision": decision,
        "awaiting_approval": False,
        "status": "auto_approved",
        "messages": [
            emit(
                AgentRole.COORDINATOR,
                AgentRole.AUDIT_LEDGER,
                "decision",
                decision.note,
                decision="approve",
                automated=True,
            )
        ],
    }


def _coerce_decision(response: Any) -> ApprovalDecision:
    """Accept a dict, a bare string, or an ApprovalDecision from the resume call."""
    if isinstance(response, ApprovalDecision):
        return response
    if isinstance(response, str):
        value = response.strip().lower()
        return ApprovalDecision(
            decision="approve" if value in {"approve", "approved", "yes", "y"} else "reject",
            reviewer="unknown",
        )
    if isinstance(response, dict):
        raw = str(response.get("decision", "reject")).strip().lower()
        return ApprovalDecision(
            decision="approve" if raw in {"approve", "approved", "yes", "y"} else "reject",
            reviewer=str(response.get("reviewer", "unknown")),
            note=str(response.get("note", "")),
        )
    return ApprovalDecision(
        decision="reject", reviewer="unknown", note=f"unrecognised resume payload: {type(response)}"
    )
