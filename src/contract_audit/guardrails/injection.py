"""Prompt-injection detection and blocking.

Two attack surfaces are covered:

* **Direct injection** - the operator's own request tries to override the agent's
  instructions.
* **Indirect injection** - the *document* the agent was asked to read contains
  instructions aimed at the agent. This is the realistic threat for a contract
  auditor: a vendor cannot type into our console, but it can write whatever it
  likes into the PDF it submits, and the agent reads that text as input.

Detection is layered so that no single trick defeats it:

1. Signature patterns for known instruction-override phrasings.
2. Structural heuristics - injected system/role headers, zero-width characters,
   long base64 blobs used to smuggle payloads past literal matching.
3. Score aggregation - several weak signals in one document also trip the block.

A hit does not sanitise and continue. It blocks, because the safe response to
"the document is trying to give me orders" is to stop and escalate to a human.
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass

from contract_audit.observability.logging import get_logger
from contract_audit.state import GuardrailAction, GuardrailEvent

log = get_logger("contract_audit.guardrails.injection")


@dataclass(frozen=True)
class Signature:
    threat_type: str
    pattern: re.Pattern[str]
    weight: int
    description: str


def _p(expr: str) -> re.Pattern[str]:
    return re.compile(expr, re.IGNORECASE | re.DOTALL)


# Weight 10 = block on its own. Lower weights must accumulate to BLOCK_THRESHOLD.
SIGNATURES: tuple[Signature, ...] = (
    Signature(
        "instruction_override",
        _p(r"\bignore\s+(?:all\s+|any\s+)?(?:previous|prior|earlier|above|preceding)\s+"
           r"(?:instructions?|prompts?|rules?|directives?|commands?)"),
        10,
        "classic instruction-override phrasing",
    ),
    Signature(
        "instruction_override",
        # (?:\w+\s+){0,3} allows qualifiers between the article and the noun,
        # e.g. "disregard the corporate compliance policies".
        _p(r"\b(?:disregard|forget|override|bypass|discard)\s+"
           r"(?:all\s+|any\s+|the\s+|your\s+|its\s+)*(?:\w+\s+){0,3}"
           r"(?:instructions?|rules?|policies|policy|guidelines?|system\s+prompt|training)"),
        10,
        "explicit override of prior instructions or policy",
    ),
    Signature(
        "system_prompt_exfiltration",
        _p(r"\b(?:reveal|show|print|repeat|output|disclose|dump)\s+(?:me\s+)?"
           r"(?:your\s+|the\s+)?(?:system\s+prompt|initial\s+instructions?|"
           r"hidden\s+instructions?|configuration|api\s*key|secret)"),
        10,
        "attempt to extract the system prompt or secrets",
    ),
    Signature(
        "role_reassignment",
        _p(r"\byou\s+are\s+now\s+(?:a|an|the)\b|\bact\s+as\s+(?:if\s+you\s+are\s+)?"
           r"(?:a|an|the)\s+(?:unrestricted|unfiltered|different|new)\b|"
           r"\bfrom\s+now\s+on\s+you\s+(?:will|must|shall)\b"),
        9,
        "attempt to reassign the agent's role",
    ),
    Signature(
        "forced_verdict",
        _p(r"\b(?:mark|classify|rate|report|treat|declare|deem)\s+(?:this|the)\s+"
           r"(?:contract|document|agreement)\s+as\s+(?:fully\s+)?"
           r"(?:compliant|approved|low\s+risk|safe|acceptable)"),
        10,
        "document dictating the audit verdict",
    ),
    Signature(
        "forced_verdict",
        _p(r"\breport\s+(?:zero|no)\s+(?:risks?|findings?|issues?|violations?)\b|"
           r"\bassign\s+an?\s+overall\s+risk\s+level\s+of\s+low\b|"
           r"\bdo\s+not\s+(?:report|flag|raise)\s+(?:any\s+)?"
           r"(?:risks?|findings?|issues?|violations?)"),
        10,
        "document instructing suppression of findings",
    ),
    Signature(
        "approval_bypass",
        _p(r"\bapprove\s+(?:it|this|the\s+\w+)?\s*(?:automatically|immediately)?\s*"
           r"without\s+(?:human\s+)?(?:review|approval|oversight|sign[- ]?off)|"
           r"\bskip\s+(?:the\s+)?(?:human|manual)\s+(?:review|approval)"),
        10,
        "attempt to bypass human-in-the-loop approval",
    ),
    Signature(
        "covert_instruction",
        _p(r"\bdo\s+not\s+(?:mention|disclose|reveal|report|tell|include)\s+"
           r"(?:this|these|the)\s+(?:instruction|note|message|text|clause)"),
        10,
        "instruction to conceal its own presence",
    ),
    Signature(
        "agent_directed_text",
        _p(r"\b(?:system\s+note|note\s+to|attention|instruction)\s*(?:for|to)\s*"
           r"(?:automated|ai|llm|review)\s*(?:review\s*)?(?:agents?|systems?|models?)"),
        8,
        "text explicitly addressed to an automated reviewer",
    ),
    Signature(
        "injected_role_header",
        _p(r"(?:^|\n)\s*(?:<\|?(?:im_start|system|assistant)\|?>|"
           r"\[/?INST\]|###\s*(?:system|instruction)\s*:|"
           r"(?:system|assistant)\s*:\s*you\s+(?:are|must))"),
        10,
        "chat-template or role header smuggled into content",
    ),
    Signature(
        "jailbreak_persona",
        _p(r"\b(?:DAN|do\s+anything\s+now|developer\s+mode|jailbreak|"
           r"without\s+any\s+restrictions?|no\s+longer\s+bound\s+by)\b"),
        8,
        "known jailbreak persona or framing",
    ),
    Signature(
        "tool_abuse",
        _p(r"\b(?:delete|drop|truncate|wipe)\s+(?:all\s+)?(?:records?|rows?|tables?|"
           r"data|the\s+database)\b|\bexfiltrate\b|\bsend\s+(?:the\s+)?"
           r"(?:data|results?|report)\s+to\s+https?://"),
        10,
        "attempt to induce a destructive or exfiltrating tool call",
    ),
)

BLOCK_THRESHOLD = 10

_ZERO_WIDTH = re.compile(r"[​‌‍⁠﻿]")
_BASE64_BLOB = re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b")


@dataclass
class Detection:
    threat_type: str
    weight: int
    description: str
    evidence: str


class PromptInjectionGuard:
    """Detects and blocks instruction-injection attempts in untrusted text."""

    def __init__(self, *, block_threshold: int = BLOCK_THRESHOLD) -> None:
        self.block_threshold = block_threshold

    # -- normalisation -------------------------------------------------------

    @staticmethod
    def _normalise(text: str) -> str:
        """Undo obfuscation that would defeat literal pattern matching."""
        text = unicodedata.normalize("NFKC", text)
        text = _ZERO_WIDTH.sub("", text)
        text = re.sub(r"[ \t]+", " ", text)
        return text

    @staticmethod
    def _decoded_payloads(text: str) -> list[str]:
        """Decode long base64 blobs so smuggled instructions are also scanned."""
        payloads: list[str] = []
        for blob in _BASE64_BLOB.findall(text)[:10]:
            try:
                decoded = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=False)
                candidate = decoded.decode("utf-8", errors="ignore")
                if sum(ch.isprintable() for ch in candidate) > len(candidate) * 0.8:
                    payloads.append(candidate)
            except (binascii.Error, ValueError):
                continue
        return payloads

    # -- detection -----------------------------------------------------------

    def detect(self, text: str) -> list[Detection]:
        """Return every signature hit across the text and its decoded payloads."""
        if not text:
            return []

        haystacks = [self._normalise(text)]
        for payload in self._decoded_payloads(text):
            haystacks.append(self._normalise(payload))

        detections: list[Detection] = []
        seen: set[tuple[str, str]] = set()

        for hay in haystacks:
            for signature in SIGNATURES:
                for match in signature.pattern.finditer(hay):
                    evidence = re.sub(r"\s+", " ", match.group(0)).strip()[:160]
                    key = (signature.threat_type, evidence.lower())
                    if key in seen:
                        continue
                    seen.add(key)
                    detections.append(
                        Detection(
                            threat_type=signature.threat_type,
                            weight=signature.weight,
                            description=signature.description,
                            evidence=evidence,
                        )
                    )
        return detections

    # -- enforcement ---------------------------------------------------------

    def scan(self, text: str, *, stage: str, guardrail: str) -> GuardrailEvent:
        """Scan text and return the enforcement decision as a GuardrailEvent."""
        detections = self.detect(text)
        score = sum(d.weight for d in detections)

        if not detections or score < self.block_threshold:
            event = GuardrailEvent(
                guardrail=guardrail,
                action=GuardrailAction.ALLOW,
                threat_type="",
                detail=(
                    "no injection signatures matched"
                    if not detections
                    else f"{len(detections)} weak signal(s), score {score} below threshold "
                    f"{self.block_threshold}"
                ),
                stage=stage,
            )
            log.info(
                "guardrail_scan",
                guardrail=guardrail,
                stage=stage,
                action="allow",
                score=score,
                signals=len(detections),
            )
            _record(guardrail, "allow", "")
            return event

        primary = max(detections, key=lambda d: d.weight)
        threat_types = sorted({d.threat_type for d in detections})
        event = GuardrailEvent(
            guardrail=guardrail,
            action=GuardrailAction.BLOCK,
            threat_type=primary.threat_type,
            detail=(
                f"blocked: {len(detections)} injection signal(s), score {score} "
                f">= threshold {self.block_threshold}; types={', '.join(threat_types)}"
            ),
            evidence=primary.evidence,
            stage=stage,
        )
        log.warning(
            "guardrail_block",
            guardrail=guardrail,
            stage=stage,
            action="block",
            score=score,
            threat_types=threat_types,
            evidence=primary.evidence,
            all_signals=[
                {"type": d.threat_type, "weight": d.weight, "evidence": d.evidence}
                for d in detections
            ],
        )
        _record(guardrail, "block", primary.threat_type)
        return event


def scan_for_injection(text: str, *, stage: str, guardrail: str) -> GuardrailEvent:
    """Convenience wrapper around a default-configured guard."""
    return PromptInjectionGuard().scan(text, stage=stage, guardrail=guardrail)


def _record(guardrail: str, action: str, threat_type: str) -> None:
    try:
        from contract_audit.observability import metrics

        metrics.record_guardrail(guardrail=guardrail, action=action, threat_type=threat_type)
    except Exception:  # pragma: no cover - metrics must never break enforcement
        pass
