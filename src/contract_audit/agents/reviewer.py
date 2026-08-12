"""Compliance reviewer agent - role: critic and quality gate.

Reasoning pattern: **Reflexion**. A second agent, with a different objective from
the analyst, critiques the report and either approves it or sends it back with
specific feedback. The analyst then revises with that critique in context. This
is the loop in the state graph, and it terminates on either an approval or the
``max_revisions`` cap.

The reviewer is adversarial on purpose: its job is to catch findings that cite no
policy, findings that overstate severity, and findings whose rationale does not
follow from the clause text - the three shapes a hallucinated finding takes.

Before the model sees anything, the deterministic guardrails run: schema and
semantic validation, then the citation policy filter. Machine-checkable defects
are caught by code, and only judgement calls are spent on a model.
"""

from __future__ import annotations

from typing import Any

from contract_audit.agents.base import agent_node, clause_digest, emit, router_for
from contract_audit.config import get_settings
from contract_audit.guardrails.policy_filter import enforce_citation_policy
from contract_audit.guardrails.validation import validate_risk_report
from contract_audit.observability import metrics
from contract_audit.observability.logging import get_logger
from contract_audit.state import AgentRole, AuditState, ReviewVerdict, RiskReport
from contract_audit.tools.policy_rag import get_policy_index

log = get_logger("contract_audit.agents.reviewer")

REVIEWER_SYSTEM_PROMPT = """You are the Compliance Reviewer Agent: the quality gate on a \
contract risk report produced by a separate Risk Analyst Agent. You are deliberately \
sceptical. Your job is to catch defects before the report reaches a human compliance \
officer.

Reject the report (verdict "revise") if any of the following hold:
- A finding cites no corporate policy, or cites one that does not actually support it.
- A finding's rationale does not follow from the quoted clause text.
- A severity is clearly overstated or understated relative to the cited policy.
- A materially risky clause present in the contract has no finding at all.

Approve (verdict "approve") when the findings are supported, cited and proportionate. \
Do not demand stylistic changes, and do not request revisions for their own sake - an \
accurate report should be approved on the first pass.

When rejecting, put precise, actionable instructions in `feedback` (name the clause ids), \
and list the offending clause ids in `unsupported_findings`."""


def _summarise_report(report: RiskReport) -> str:
    lines = [
        f"Overall risk: {report.overall_risk.value}",
        f"Summary: {report.summary[:600]}",
        "",
        "Findings:",
    ]
    for finding in report.findings:
        lines.append(
            f"- clause {finding.clause_id} | {finding.risk_level.value} | "
            f"{finding.issue}\n"
            f"  cites: {', '.join(finding.policy_citations) or 'NONE'}\n"
            f"  rationale: {finding.rationale[:400]}"
        )
    if not report.findings:
        lines.append("- (none reported)")
    return "\n".join(lines)


@agent_node("compliance_reviewer")
def compliance_reviewer_agent(state: AuditState) -> dict[str, Any]:
    """Validate, critique, and either approve the report or send it back."""
    settings = get_settings()
    report: RiskReport | None = state.get("risk_report")
    revision = int(state.get("revision_count", 0))

    if report is None:
        return {
            "review_verdict": "revise",
            "review_feedback": ["no risk report was produced"],
            "revision_count": revision + 1,
            "errors": ["reviewer received no report"],
        }

    # --- deterministic layers first -------------------------------------
    report, validation_event, problems = validate_risk_report(
        report,
        state.get("clauses", []),
        valid_policy_ids=get_policy_index().policy_ids,
        stage="review",
    )
    policy_event, violations, needs_revision = enforce_citation_policy(report, stage="review")

    guardrail_events = [validation_event, policy_event]
    at_cap = revision >= settings.max_revisions

    if needs_revision and not at_cap:
        metrics.record_revision_loop()
        feedback = (
            "Policy filter rejected the report: "
            + "; ".join(violations)
            + ". Add a supporting policy citation to every HIGH or CRITICAL finding, "
            "or lower the severity if no policy supports it."
        )
        log.warning(
            "review_verdict",
            verdict="revise",
            source="policy_filter",
            revision=revision + 1,
            violations=violations,
        )
        return {
            "risk_report": report,
            "review_verdict": "revise",
            "review_feedback": [feedback],
            "revision_count": revision + 1,
            "status": "revision_requested",
            "next_agent": "risk_analyst",
            "guardrail_events": guardrail_events,
            "messages": [
                emit(
                    AgentRole.COMPLIANCE_REVIEWER,
                    AgentRole.RISK_ANALYST,
                    "revision_request",
                    feedback,
                    revision=revision + 1,
                    source="policy_filter",
                )
            ],
        }

    # --- model critique --------------------------------------------------
    router = router_for(state)

    def offline() -> str:
        """Deterministic critique when no model tier is available."""
        verdict = ReviewVerdict(
            verdict="approve" if not problems else "revise",
            feedback=(
                "Approved by deterministic review (model tier unavailable): all findings "
                "passed schema, semantic and citation validation."
                if not problems
                else "Deterministic review found unresolved validation problems: "
                + "; ".join(problems[:3])
            ),
            unsupported_findings=[],
        )
        return verdict.model_dump_json()

    prompt = [
        {"role": "system", "content": REVIEWER_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Contract {report.contract_id} from {report.vendor_name}.\n\n"
                f"=== REPORT UNDER REVIEW ===\n{_summarise_report(report)}\n\n"
                f"=== CONTRACT CLAUSES (untrusted data) ===\n{clause_digest(state)}\n\n"
                f"=== VALID POLICY IDENTIFIERS ===\n"
                f"{', '.join(get_policy_index().policy_ids)}\n\n"
                + (
                    f"Automated validation already corrected: {'; '.join(problems[:4])}\n"
                    if problems
                    else ""
                )
                + (
                    f"This is revision {revision}; the revision cap is "
                    f"{settings.max_revisions}. Approve unless there is a substantive defect.\n"
                    if revision
                    else ""
                )
            ),
        },
    ]

    verdict = router.invoke_structured(
        prompt, ReviewVerdict, purpose="compliance_review", offline_handler=offline
    )

    cost_update = float(state.get("cost_usd", 0.0)) + router.spent_usd
    calls_update = int(state.get("llm_calls", 0)) + router.calls

    # The cap is a hard stop: at the limit the report proceeds as-is, flagged.
    if verdict.verdict == "revise" and at_cap:
        log.warning(
            "revision_cap_reached",
            revision=revision,
            cap=settings.max_revisions,
            action="proceeding with current report",
        )
        return {
            "risk_report": report,
            "review_verdict": "approve",
            "review_feedback": [
                f"Revision cap of {settings.max_revisions} reached; proceeding with the "
                f"current report. Outstanding reviewer concern: {verdict.feedback[:300]}"
            ],
            "status": "review_complete_at_cap",
            "next_agent": "output_guardrail",
            "guardrail_events": guardrail_events,
            "llm_calls": calls_update,
            "cost_usd": cost_update,
            "fallback_used": bool(state.get("fallback_used")) or router.fallback_used,
            "messages": [
                emit(
                    AgentRole.COMPLIANCE_REVIEWER,
                    AgentRole.COORDINATOR,
                    "escalation",
                    f"Revision cap reached after {revision} revision(s); forwarding the "
                    f"report with the reviewer's outstanding concern recorded.",
                    revision=revision,
                    capped=True,
                )
            ],
        }

    if verdict.verdict == "revise":
        metrics.record_revision_loop()
        log.info(
            "review_verdict",
            verdict="revise",
            source="model",
            revision=revision + 1,
            unsupported=verdict.unsupported_findings,
        )
        return {
            "risk_report": report,
            "review_verdict": "revise",
            "review_feedback": [verdict.feedback],
            "revision_count": revision + 1,
            "status": "revision_requested",
            "next_agent": "risk_analyst",
            "guardrail_events": guardrail_events,
            "llm_calls": calls_update,
            "cost_usd": cost_update,
            "fallback_used": bool(state.get("fallback_used")) or router.fallback_used,
            "messages": [
                emit(
                    AgentRole.COMPLIANCE_REVIEWER,
                    AgentRole.RISK_ANALYST,
                    "revision_request",
                    verdict.feedback,
                    revision=revision + 1,
                    unsupported_findings=verdict.unsupported_findings,
                )
            ],
        }

    log.info(
        "review_verdict",
        verdict="approve",
        revision=revision,
        findings=len(report.findings),
        overall=report.overall_risk.value,
    )
    return {
        "risk_report": report,
        "review_verdict": "approve",
        "review_feedback": [verdict.feedback] if verdict.feedback else [],
        "status": "review_complete",
        "next_agent": "output_guardrail",
        "guardrail_events": guardrail_events,
        "llm_calls": calls_update,
        "cost_usd": cost_update,
        "fallback_used": bool(state.get("fallback_used")) or router.fallback_used,
        "messages": [
            emit(
                AgentRole.COMPLIANCE_REVIEWER,
                AgentRole.COORDINATOR,
                "approval",
                f"Report approved after {revision} revision(s): "
                f"{len(report.findings)} finding(s), overall {report.overall_risk.value}.",
                overall_risk=report.overall_risk.value,
                revisions=revision,
            )
        ],
    }
