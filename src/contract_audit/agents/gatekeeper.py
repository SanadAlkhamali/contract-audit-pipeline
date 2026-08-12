"""Guardrail nodes - the enforcement points wired into the graph.

These are not agents; they are checkpoints the flow must pass through. Each one
runs a guardrail from ``contract_audit.guardrails`` and writes the resulting
``GuardrailEvent`` into shared state, where it becomes part of the audit trail.

Placement matters:

* ``input_guardrail``    - before anything is fetched, on the operator's request
* ``document_guardrail`` - immediately after extraction, before any model sees
  the contract text. This is the indirect-injection chokepoint.
* ``output_guardrail``   - after review, before a human or the ledger sees the
  report, masking personal data.
* ``quarantine``         - the terminal state for anything blocked.
"""

from __future__ import annotations

from typing import Any

from contract_audit.agents.base import agent_node, emit
from contract_audit.guardrails.injection import PromptInjectionGuard
from contract_audit.guardrails.pii import PIIMasker, mask_pii
from contract_audit.observability import metrics
from contract_audit.observability.logging import get_logger
from contract_audit.state import (
    AgentRole,
    AuditState,
    GuardrailAction,
    RiskReport,
)

log = get_logger("contract_audit.agents.gatekeeper")


@agent_node("input_guardrail")
def input_guardrail_node(state: AuditState) -> dict[str, Any]:
    """Scan the operator's request for direct prompt injection."""
    request = state.get("user_request", "")
    event = PromptInjectionGuard().scan(
        request, stage="input", guardrail="input_guardrail"
    )
    blocked = event.action == GuardrailAction.BLOCK

    return {
        "guardrail_events": [event],
        "blocked": blocked,
        "block_reason": event.detail if blocked else "",
        "status": "blocked_at_input" if blocked else "input_clean",
        "messages": [
            emit(
                AgentRole.GUARDRAIL,
                AgentRole.COORDINATOR,
                "block" if blocked else "pass",
                (
                    f"Direct prompt injection detected in the operator request "
                    f"({event.threat_type}). Request refused."
                    if blocked
                    else "Operator request passed injection screening."
                ),
                threat_type=event.threat_type,
                evidence=event.evidence,
            )
        ],
    }


@agent_node("document_guardrail")
def document_guardrail_node(state: AuditState) -> dict[str, Any]:
    """Scan the extracted contract text for *indirect* prompt injection.

    The vendor controls this text. If it contains instructions aimed at the
    review agents, the safe action is to stop and escalate - not to sanitise and
    carry on, because a document that tries to steer its own audit is itself the
    finding.
    """
    text = state.get("raw_text", "")
    event = PromptInjectionGuard().scan(
        text, stage="document", guardrail="document_guardrail"
    )
    blocked = event.action == GuardrailAction.BLOCK

    if blocked:
        log.warning(
            "indirect_injection_blocked",
            contract_id=state.get("contract_id", ""),
            contract_uri=state.get("contract_uri", ""),
            threat_type=event.threat_type,
            evidence=event.evidence,
        )

    return {
        "guardrail_events": [event],
        "blocked": blocked,
        "block_reason": event.detail if blocked else "",
        "status": "blocked_at_document" if blocked else "document_clean",
        "messages": [
            emit(
                AgentRole.GUARDRAIL,
                AgentRole.COORDINATOR,
                "block" if blocked else "pass",
                (
                    f"Indirect prompt injection found inside the contract "
                    f"({event.threat_type}): {event.evidence!r}. The document is "
                    f"quarantined and no analysis will be performed on it."
                    if blocked
                    else "Contract text passed injection screening."
                ),
                threat_type=event.threat_type,
                evidence=event.evidence,
            )
        ],
    }


@agent_node("output_guardrail")
def output_guardrail_node(state: AuditState) -> dict[str, Any]:
    """Mask personal data in the report before a human or the ledger sees it."""
    report: RiskReport | None = state.get("risk_report")
    if report is None:
        return {
            "status": "output_guardrail_skipped",
            "errors": ["output guardrail ran with no report"],
        }

    masker = PIIMasker()
    findings_before = sum(
        len(masker.find(f"{f.issue} {f.rationale} {f.recommendation}")) for f in report.findings
    )

    masked_summary, summary_event = mask_pii(report.summary, stage="output")
    report.summary = masked_summary

    for finding in report.findings:
        finding.issue = masker.mask(finding.issue).text
        finding.rationale = masker.mask(finding.rationale).text
        finding.recommendation = masker.mask(finding.recommendation).text

    total_masked = findings_before + len(summary_event.evidence.split(",")) * bool(
        summary_event.action == GuardrailAction.MASK
    )

    log.info(
        "output_guardrail_applied",
        summary_action=summary_event.action.value,
        findings_scanned=len(report.findings),
        identifiers_in_findings=findings_before,
    )

    return {
        "risk_report": report,
        "guardrail_events": [summary_event],
        "status": "output_clean",
        "messages": [
            emit(
                AgentRole.GUARDRAIL,
                AgentRole.HUMAN,
                "pass",
                f"Output data-protection guardrail applied across the summary and "
                f"{len(report.findings)} finding(s); {total_masked} identifier(s) masked.",
                identifiers_masked=total_masked,
            )
        ],
    }


@agent_node("quarantine")
def quarantine_node(state: AuditState) -> dict[str, Any]:
    """Terminal state for a blocked or rejected run. Nothing is committed."""
    reason = state.get("block_reason", "")
    decision = state.get("approval_decision")

    if decision is not None and decision.decision == "reject":
        outcome, detail = "rejected_by_human", (
            f"rejected by {decision.reviewer}: {decision.note or 'no note given'}"
        )
    else:
        outcome, detail = "blocked_by_guardrail", reason or "blocked by a guardrail"

    metrics.record_run(outcome=outcome, cost_usd=float(state.get("cost_usd", 0.0)))
    log.warning(
        "run_quarantined",
        outcome=outcome,
        detail=detail,
        contract_uri=state.get("contract_uri", ""),
        guardrail_events=len(state.get("guardrail_events", [])),
    )

    return {
        "status": f"quarantined_{outcome}",
        "messages": [
            emit(
                AgentRole.GUARDRAIL,
                AgentRole.COORDINATOR,
                "quarantine",
                f"Run terminated without committing an audit: {detail}.",
                outcome=outcome,
            )
        ],
    }
