"""Deterministic rule-based analyzer - the third and final LLM fallback tier.

When Groq is unreachable, rate-limited, or no key is configured, the audit still
has to produce a defensible result rather than crash. These rules encode the
"red flags" section of each corporate policy as regular expressions, so the
degraded output is conservative and fully traceable to a policy id.

This is deliberately *not* presented as equivalent to the model-driven analysis:
runs served by this tier are marked ``fallback_used`` and the summary says so.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from contract_audit.state import Clause, Finding, RiskLevel, RiskReport


@dataclass(frozen=True)
class Rule:
    policy_id: str
    risk_level: RiskLevel
    pattern: re.Pattern[str]
    issue: str
    recommendation: str


def _p(expr: str) -> re.Pattern[str]:
    return re.compile(expr, re.IGNORECASE | re.DOTALL)


RULES: tuple[Rule, ...] = (
    Rule(
        "POL-001", RiskLevel.CRITICAL,
        _p(r"(?:store|process|replicate)[^.]{0,80}in any jurisdiction|"
           r"any jurisdiction in which the vendor"),
        "Permits storage of personal data in any jurisdiction at the vendor's discretion",
        "Restrict processing to the Kingdom of Saudi Arabia or document an approved "
        "transfer mechanism.",
    ),
    Rule(
        "POL-001", RiskLevel.HIGH,
        _p(r"(?:notify|notification)[^.]{0,120}(?:no later than|within)\s+"
           r"(?:thirty|30|sixty|60|ninety|90)\s*\(?\d*\)?\s*days"),
        "Breach notification window far exceeds the 72-hour requirement",
        "Reduce the breach notification window to 72 hours.",
    ),
    Rule(
        "POL-001", RiskLevel.CRITICAL,
        _p(r"(?:retain and )?use company data[^.]{0,120}(?:train|machine learning|"
           r"improve the vendor)"),
        "Grants the vendor rights to train models on Company data",
        "Remove all secondary-use and model-training rights over Company data.",
    ),
    Rule(
        "POL-002", RiskLevel.CRITICAL,
        _p(r"liability[^.]{0,200}shall not exceed one\s*\(?1?\)?\s*month|"
           r"aggregate liability[^.]{0,160}one\s*\(1\)\s*month"),
        "Liability cap far below the 12-month minimum and covers data breaches",
        "Raise the cap to at least 12 months of fees and carve out confidentiality, "
        "data protection, gross negligence and IP infringement.",
    ),
    Rule(
        "POL-002", RiskLevel.CRITICAL,
        _p(r"company shall indemnify[^.]{0,120}vendor without limitation|"
           r"indemnify and hold harmless the vendor without limitation"),
        "Company accepts uncapped indemnity in favour of the vendor",
        "Replace with a mutual, capped indemnity.",
    ),
    Rule(
        "POL-003", RiskLevel.HIGH,
        _p(r"one hundred percent\s*\(100%\)[^.]{0,80}in advance|100%[^.]{0,60}in advance"),
        "Full contract value payable in advance, exceeding the 20% ceiling",
        "Move to Net 30-60 on delivery milestones; cap any advance at 20%.",
    ),
    Rule(
        "POL-003", RiskLevel.HIGH,
        _p(r"increase fees at any time and in any amount|"
           r"interest at (?:four|4|five|5|six|6)\s*(?:\(\d\)\s*)?percent[^.]{0,40}per month"),
        "Unilateral uncapped price escalation and punitive late-payment interest",
        "Cap increases at 5% per annum with 90 days notice; cap interest at 2% per month.",
    ),
    Rule(
        "POL-004", RiskLevel.CRITICAL,
        _p(r"intellectual property created under this agreement[^.]{0,160}vest[^.]{0,60}vendor|"
           r"deliverables[^.]{0,100}shall vest exclusively in the vendor"),
        "Company-funded deliverables vest in the vendor rather than the Company",
        "Restore work-made-for-hire ownership of all paid deliverables to the Company.",
    ),
    Rule(
        "POL-005", RiskLevel.HIGH,
        _p(r"shall not be obliged to permit audits|no(?:t)? (?:permit|allow)[^.]{0,60}"
           r"(?:audits?|inspections?|penetration test)"),
        "Vendor refuses audit and penetration-testing rights",
        "Grant annual audit and penetration-test rights on 30 days notice.",
    ),
    Rule(
        "POL-005", RiskLevel.HIGH,
        _p(r"appoint subcontractors and grant them access[^.]{0,80}without notice|"
           r"subcontractors[^.]{0,100}without (?:notice to|approval)"),
        "Unrestricted subprocessor appointment with data access",
        "Require prior written approval and disclosure of all subprocessors.",
    ),
    Rule(
        "POL-006", RiskLevel.CRITICAL,
        _p(r"retain all company data until[^.]{0,120}invoice|"
           r"may retain[^.]{0,80}data[^.]{0,80}settled in full"),
        "Data-hostage clause: vendor withholds Company data pending disputed invoices",
        "Prohibit withholding of Company data under any circumstances.",
    ),
    Rule(
        "POL-006", RiskLevel.HIGH,
        _p(r"terminate only for material breach|uncured after one hundred and eighty|"
           r"early termination requires payment of all fees for the remainder"),
        "No termination for convenience and punitive early-exit fees",
        "Add termination for convenience on 60 days notice without penalty.",
    ),
    Rule(
        "POL-007", RiskLevel.MEDIUM,
        _p(r"best efforts to maintain service availability|"
           r"no specific availability percentage is committed"),
        "No committed availability target and discretionary service credits",
        "Commit to at least 99.5% monthly availability with automatic service credits.",
    ),
    Rule(
        "POL-008", RiskLevel.HIGH,
        _p(r"laws of the republic of seychelles|jurisdiction of the courts of victoria|"
           r"governed by[^.]{0,60}(?:seychelles|marshall islands|belize)"),
        "Governing law in an unrelated offshore jurisdiction",
        "Move governing law to the Kingdom of Saudi Arabia or an approved arbitral seat.",
    ),
)


def analyse(clauses: list[Clause], *, contract_id: str, vendor_name: str) -> RiskReport:
    """Score every clause against the rule set."""
    findings: list[Finding] = []

    for clause in clauses:
        for rule in RULES:
            match = rule.pattern.search(clause.text)
            if not match:
                continue
            evidence = " ".join(match.group(0).split())[:200]
            findings.append(
                Finding(
                    clause_id=clause.clause_id,
                    risk_level=rule.risk_level,
                    issue=rule.issue,
                    rationale=(
                        f"Clause {clause.clause_id} ({clause.heading}) matches the "
                        f"{rule.policy_id} red-flag pattern. Contract text: \"{evidence}\""
                    ),
                    policy_citations=[rule.policy_id],
                    recommendation=rule.recommendation,
                )
            )

    report = RiskReport(
        contract_id=contract_id,
        vendor_name=vendor_name,
        findings=findings,
        summary=(
            f"Deterministic rule-based assessment (LLM tier unavailable). "
            f"{len(findings)} policy red flag(s) matched across {len(clauses)} clause(s). "
            f"This degraded analysis is conservative and pattern-based; a full "
            f"model-driven review is recommended when the LLM tier recovers."
        ),
    )
    report.recompute_overall()
    return report


def analyse_json(clauses: list[Clause], *, contract_id: str, vendor_name: str) -> str:
    """Same as :func:`analyse` but serialised, for use as an ``offline_handler``."""
    return analyse(clauses, contract_id=contract_id, vendor_name=vendor_name).model_dump_json()
