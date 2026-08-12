"""Enforced safety layers.

Each guardrail here *acts*: it blocks, masks, or forces a revision. None of them
are advisory. Every decision produces a ``GuardrailEvent`` that is logged and
counted, so enforcement is provable after the fact.

Layers, in the order the graph applies them:

1. ``injection``      - input guardrail on the operator's request
2. ``injection``      - document guardrail on text extracted from the contract
                        (indirect prompt injection)
3. ``pii``            - data-protection guardrail masking personal data on output
4. ``validation``     - schema validation of model output
5. ``policy_filter``  - policy enforcement: unsupported findings force revision
"""

from contract_audit.guardrails.injection import PromptInjectionGuard, scan_for_injection
from contract_audit.guardrails.pii import PIIMasker, mask_pii
from contract_audit.guardrails.policy_filter import enforce_citation_policy
from contract_audit.guardrails.validation import validate_risk_report

__all__ = [
    "PIIMasker",
    "PromptInjectionGuard",
    "enforce_citation_policy",
    "mask_pii",
    "scan_for_injection",
    "validate_risk_report",
]
