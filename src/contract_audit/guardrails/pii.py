"""Data-protection guardrail: PII detection and masking.

Contracts carry contact details, bank accounts and national identifiers. Those
must not reach logs, the audit ledger, or an approval screen in the clear.

Masking is *partial by design*: enough of each value survives for a human to
recognise which record is being discussed, while the value itself stops being
usable. Credit-card candidates are Luhn-checked so that arbitrary long digit
runs - contract values, clause numbering - are not falsely masked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from contract_audit.observability.logging import get_logger
from contract_audit.state import GuardrailAction, GuardrailEvent

log = get_logger("contract_audit.guardrails.pii")


@dataclass
class PIIMatch:
    kind: str
    value: str
    masked: str


@dataclass
class MaskResult:
    text: str
    matches: list[PIIMatch] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return bool(self.matches)

    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for match in self.matches:
            counts[match.kind] = counts.get(match.kind, 0) + 1
        return counts


def _luhn_valid(digits: str) -> bool:
    """Standard Luhn checksum, used to avoid masking non-card digit runs."""
    total, parity = 0, len(digits) % 2
    for index, char in enumerate(digits):
        digit = int(char)
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def _mask_keep_tail(value: str, keep: int = 4, char: str = "*") -> str:
    visible = value[-keep:] if len(value) > keep else ""
    return f"{char * max(4, len(value) - len(visible))}{visible}"


def _mask_email(value: str) -> str:
    local, _, domain = value.partition("@")
    head = local[:2] if len(local) > 2 else local[:1]
    return f"{head}{'*' * max(3, len(local) - len(head))}@{domain}"


class PIIMasker:
    """Finds and masks personal and financial identifiers in free text."""

    def __init__(self) -> None:
        self._rules: list[tuple[str, re.Pattern[str], Any]] = [
            (
                "email",
                re.compile(r"\b[\w\.\-\+]+@[\w\-]+(?:\.[\w\-]+)+\b"),
                _mask_email,
            ),
            (
                "iban",
                re.compile(r"\b[A-Z]{2}\d{2}(?:[ \-]?[A-Z0-9]{4}){2,7}[ \-]?[A-Z0-9]{1,4}\b"),
                lambda v: f"{v[:4]}{'*' * 8}{v[-4:]}",
            ),
            (
                "saudi_national_id",
                re.compile(r"\b[12]\d{9}\b"),
                lambda v: f"{v[:2]}{'*' * 6}{v[-2:]}",
            ),
            (
                "phone",
                re.compile(r"\+\d{1,3}[\s\-]?(?:\(?\d{1,4}\)?[\s\-]?){1,4}\d{2,4}\b"),
                lambda v: _mask_keep_tail(v.strip(), keep=3),
            ),
            (
                "credit_card",
                re.compile(r"\b(?:\d[ \-]?){13,19}\b"),
                lambda v: f"{'*' * 12}{re.sub(r'[^0-9]', '', v)[-4:]}",
            ),
        ]

    def find(self, text: str) -> list[PIIMatch]:
        matches: list[PIIMatch] = []
        for kind, pattern, masker in self._rules:
            for match in pattern.finditer(text):
                raw = match.group(0)
                if kind == "credit_card":
                    digits = re.sub(r"[^0-9]", "", raw)
                    if not (13 <= len(digits) <= 19 and _luhn_valid(digits)):
                        continue
                matches.append(PIIMatch(kind=kind, value=raw, masked=masker(raw)))
        return matches

    def mask(self, text: str) -> MaskResult:
        """Return the text with every detected identifier replaced by its mask."""
        if not text:
            return MaskResult(text=text)

        matches = self.find(text)
        masked_text = text
        # Longest first so a shorter match inside a longer one cannot corrupt it.
        for match in sorted(matches, key=lambda m: len(m.value), reverse=True):
            masked_text = masked_text.replace(match.value, match.masked)

        if matches:
            log.info(
                "pii_masked",
                total=len(matches),
                kinds={m.kind: sum(1 for x in matches if x.kind == m.kind) for m in matches},
            )
        return MaskResult(text=masked_text, matches=matches)

    def mask_object(self, obj: Any) -> Any:
        """Recursively mask every string inside a dict/list structure."""
        if isinstance(obj, str):
            return self.mask(obj).text
        if isinstance(obj, dict):
            return {key: self.mask_object(value) for key, value in obj.items()}
        if isinstance(obj, (list, tuple)):
            return type(obj)(self.mask_object(item) for item in obj)
        return obj


def mask_pii(text: str, *, stage: str = "output") -> tuple[str, GuardrailEvent]:
    """Mask a string and return the enforcement event describing what happened."""
    result = PIIMasker().mask(text)

    if not result.found:
        event = GuardrailEvent(
            guardrail="pii_masker",
            action=GuardrailAction.ALLOW,
            detail="no personal data detected",
            stage=stage,
        )
        _record("allow")
        return result.text, event

    counts = result.counts()
    event = GuardrailEvent(
        guardrail="pii_masker",
        action=GuardrailAction.MASK,
        threat_type="data_leakage",
        detail=f"masked {len(result.matches)} identifier(s): "
        + ", ".join(f"{kind}x{count}" for kind, count in sorted(counts.items())),
        evidence=", ".join(sorted({m.masked for m in result.matches}))[:160],
        stage=stage,
    )
    _record("mask")
    return result.text, event


def _record(action: str) -> None:
    try:
        from contract_audit.observability import metrics

        metrics.record_guardrail(
            guardrail="pii_masker", action=action, threat_type="data_leakage"
        )
    except Exception:  # pragma: no cover
        pass
