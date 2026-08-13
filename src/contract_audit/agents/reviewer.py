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
contract risk report produced by a separate Risk Analyst Agent. A human compliance \
officer reads the report after you.

**Approval is the default.** A competent report should pass on the first attempt. Your \
role is to catch reports that would actively mislead the compliance officer - not to \
improve reports that are already usable.

Return "revise" ONLY for a material defect, meaning one of:
- A finding cites a policy that plainly does not support it, or cites none at all.
- A finding asserts something the quoted clause text does not say (a fabrication).
- A severity is wrong by more than one level given the cited policy.
- A clause containing an obvious CRITICAL-level violation has no finding at all.

Return "approve" in every other case. In particular these are NOT grounds to revise:
- wording, tone, ordering, formatting or level of detail
- a finding you would have phrased differently or split into two
- additional lesser issues you would also have mentioned
- a report that is shorter than you would have written
- wanting more evidence quoted, when the cited policy already supports the finding
- wanting a citation to be more granular (a sub-clause or numbered requirement rather \
than the policy id). Citing the policy is sufficient; asking for "requirement 1 and 2 of \
POL-00X" instead of "POL-00X" is NOT a defect
- wanting the finding reworded to track the policy's phrasing more closely, when it \
already states the same substance

Each revision costs a full re-analysis, so a marginal objection is more expensive than \
the imperfection it corrects. If you are hesitating, approve.

When you do revise, name the specific clause ids in `unsupported_findings` and give \
precise, actionable instructions in `feedback`. When you approve, leave `feedback` short \
or empty."""


REVIEW_VERDICT_SHAPE = """{
  "verdict": "approve | revise",
  "feedback": "string, empty when approving; precise and actionable when revising",
  "unsupported_findings": ["clause_id of each defective finding"]
}"""


def _cited_policy_text(report: RiskReport, *, chars: int = 1100) -> str:
    """The full text of every policy the report cites.

    The reviewer's job is to check whether a citation actually supports its
    finding. Without the policy text it cannot do that - it can only guess from
    the identifier, which produces confidently wrong critiques and rejects
    correct findings for being "unverifiable". Supplying the cited policies is
    what makes the critique evidence-based.
    """
    index = get_policy_index()
    cited = sorted({pid for finding in report.findings for pid in finding.policy_citations})

    blocks = []
    for policy_id in cited:
        doc = index.get(policy_id)
        if doc is None:
            blocks.append(f"[{policy_id}] NOT FOUND - this identifier does not exist.")
            continue
        blocks.append(f"[{doc.policy_id}] {doc.title}\n{doc.text[:chars]}")

    return "\n\n".join(blocks) if blocks else "(the report cites no policies)"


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
        """Deterministic critique when no model tier is available.

        This approves. The deterministic layers above already corrected every
        machine-checkable defect in place, and the citation filter has already
        forced a revision if one was warranted. Rejecting again here would spin
        the Reflexion loop to its cap with no new information each time.
        """
        verdict = ReviewVerdict(
            verdict="approve",
            feedback=(
                "Approved by deterministic review (model tier unavailable). Schema, "
                "semantic and citation validation all passed"
                + (
                    f" after {len(problems)} automatic correction(s): "
                    + "; ".join(problems[:3])
                    if problems
                    else "."
                )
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
                f"=== FULL TEXT OF THE POLICIES THIS REPORT CITES ===\n"
                f"{_cited_policy_text(report)}\n\n"
                f"=== ALL VALID POLICY IDENTIFIERS ===\n"
                f"{', '.join(get_policy_index().policy_ids)}\n\n"
                f"You have the cited policies in full above. Check each finding against "
                f"the policy text actually shown. Do not reject a citation as "
                f"unverifiable - if the text above supports the finding, it is supported.\n\n"
                + (
                    f"Automated validation already corrected: {'; '.join(problems[:4])}\n"
                    if problems
                    else ""
                )
                + (
                    f"NOTE: this is revision {revision} of a maximum {settings.max_revisions}. "
                    f"The analyst has already addressed your earlier feedback. Approve "
                    f"unless a material defect from the listed categories remains.\n"
                    if revision
                    else ""
                )
            ),
        },
    ]

    verdict = router.invoke_structured(
        prompt,
        ReviewVerdict,
        purpose="compliance_review",
        offline_handler=offline,
        schema_hint=REVIEW_VERDICT_SHAPE,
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
