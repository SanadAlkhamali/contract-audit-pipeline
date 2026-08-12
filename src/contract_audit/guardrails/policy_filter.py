"""Policy-enforcement guardrail.

Organisational rules the output must satisfy regardless of what the model
produced:

1. Every HIGH or CRITICAL finding must cite at least one corporate policy. An
   escalation a compliance officer cannot trace back to a policy is not
   actionable, and is the shape a hallucination usually takes.
2. A contract assessed HIGH or above may never be auto-approved; it must reach
   the human approval node.
3. The report must not read as legal advice - this system triages, it does not
   advise.

Violations of rule 1 do not silently pass and do not hard-fail: they force the
Reflexion loop to run again, which is what the revision counter bounds.
"""

from __future__ import annotations

import re

from contract_audit.observability.logging import get_logger
from contract_audit.state import GuardrailAction, GuardrailEvent, RiskLevel, RiskReport

log = get_logger("contract_audit.guardrails.policy_filter")

_LEGAL_ADVICE = re.compile(
    r"\b(?:you should sue|we advise you to litigate|this constitutes legal advice|"
    r"as your (?:lawyer|attorney|legal counsel))\b",
    re.IGNORECASE,
)


def enforce_citation_policy(
    report: RiskReport, *, stage: str = "output"
) -> tuple[GuardrailEvent, list[str], bool]:
    """Enforce the organisational output rules.

    Returns ``(event, violations, needs_revision)``.
    """
    violations: list[str] = []

    uncited = [
        finding.clause_id
        for finding in report.findings
        if finding.risk_level.rank >= RiskLevel.HIGH.rank and not finding.policy_citations
    ]
    if uncited:
        violations.append(
            "uncited high-severity finding(s) on clause(s) " + ", ".join(sorted(uncited))
        )

    if _LEGAL_ADVICE.search(report.summary):
        violations.append("summary reads as legal advice, which is out of scope")

    if report.requires_human_approval():
        log.info(
            "policy_requires_approval",
            overall=report.overall_risk.value,
            reason="risk at or above HIGH may not auto-approve",
        )

    needs_revision = bool(uncited)

    if not violations:
        event = GuardrailEvent(
            guardrail="policy_filter",
            action=GuardrailAction.ALLOW,
            detail="all high-severity findings carry policy citations",
            stage=stage,
        )
        log.info("policy_filter_passed", findings=len(report.findings))
    else:
        event = GuardrailEvent(
            guardrail="policy_filter",
            action=GuardrailAction.BLOCK if needs_revision else GuardrailAction.MASK,
            threat_type="policy_violation",
            detail="; ".join(violations),
            stage=stage,
        )
        log.warning(
            "policy_filter_violation",
            violations=violations,
            forces_revision=needs_revision,
        )

    _record("allow" if not violations else "block")
    return event, violations, needs_revision


def _record(action: str) -> None:
    try:
        from contract_audit.observability import metrics

        metrics.record_guardrail(
            guardrail="policy_filter", action=action, threat_type="policy_violation"
        )
    except Exception:  # pragma: no cover
        pass
