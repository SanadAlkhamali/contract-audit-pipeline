"""Output-validation guardrail.

Schema conformance alone is not enough: a model can emit a structurally valid
report that references clauses which do not exist, or whose stated overall risk
contradicts its own findings. This layer enforces *semantic* consistency against
the actual contract before the report is allowed to move on.
"""

from __future__ import annotations

import re

from contract_audit.observability.logging import get_logger
from contract_audit.state import (
    Clause,
    GuardrailAction,
    GuardrailEvent,
    RiskReport,
)

log = get_logger("contract_audit.guardrails.validation")

_CLAUSE_LABEL = re.compile(r"^\s*(?:clause|section|article)?\s*[#:]?\s*", re.IGNORECASE)


def _normalise_clause_id(clause_id: str) -> str:
    """Reduce 'Clause 2.', 'section 2' and '2' to a comparable form."""
    stripped = _CLAUSE_LABEL.sub("", str(clause_id))
    return stripped.strip().rstrip(".:)").strip().lower()


def validate_risk_report(
    report: RiskReport,
    clauses: list[Clause],
    *,
    valid_policy_ids: list[str] | None = None,
    stage: str = "output",
) -> tuple[RiskReport, GuardrailEvent, list[str]]:
    """Check a report against the contract it claims to describe.

    Returns the corrected report, the enforcement event, and the list of problems
    found. Hallucinated clause references and hallucinated policy citations are
    dropped rather than trusted, and the overall risk is always recomputed from
    the surviving findings rather than taken from the model's word.
    """
    problems: list[str] = []
    known_clauses = {clause.clause_id for clause in clauses}
    known_policies = set(valid_policy_ids or [])
    # Models routinely echo the prompt's label ("clause 2", "Clause 2.1") rather
    # than the bare id. That is a formatting slip, not a hallucinated reference,
    # so normalise before deciding a clause does not exist.
    normalised = {_normalise_clause_id(cid): cid for cid in known_clauses}

    kept = []
    for finding in report.findings:
        if known_clauses and finding.clause_id not in known_clauses:
            repaired = normalised.get(_normalise_clause_id(finding.clause_id))
            if repaired is not None:
                problems.append(
                    f"normalised clause reference '{finding.clause_id}' -> '{repaired}'"
                )
                finding.clause_id = repaired
            else:
                problems.append(
                    f"finding references clause '{finding.clause_id}' which is not in the contract"
                )
                continue

        if known_policies:
            good = [p for p in finding.policy_citations if p in known_policies]
            invented = [p for p in finding.policy_citations if p not in known_policies]
            if invented:
                problems.append(
                    f"clause {finding.clause_id}: dropped hallucinated policy citation(s) "
                    f"{', '.join(invented)}"
                )
            finding.policy_citations = good

        kept.append(finding)

    report.findings = kept

    declared = report.overall_risk
    recomputed = report.recompute_overall()
    if declared != recomputed:
        problems.append(
            f"overall risk corrected from {declared.value} to {recomputed.value} "
            f"(recomputed from findings)"
        )

    if not problems:
        event = GuardrailEvent(
            guardrail="output_validation",
            action=GuardrailAction.ALLOW,
            detail=f"report valid: {len(report.findings)} finding(s), overall {recomputed.value}",
            stage=stage,
        )
        log.info("validation_passed", findings=len(report.findings), overall=recomputed.value)
    else:
        event = GuardrailEvent(
            guardrail="output_validation",
            action=GuardrailAction.MASK,  # corrected in place rather than blocked
            threat_type="hallucination",
            detail=f"corrected {len(problems)} issue(s): " + "; ".join(problems[:4]),
            stage=stage,
        )
        log.warning(
            "validation_corrections", count=len(problems), problems=problems[:8],
            overall=recomputed.value,
        )

    _record("allow" if not problems else "correct")
    return report, event, problems


def _record(action: str) -> None:
    try:
        from contract_audit.observability import metrics

        metrics.record_guardrail(
            guardrail="output_validation", action=action, threat_type="hallucination"
        )
    except Exception:  # pragma: no cover
        pass
