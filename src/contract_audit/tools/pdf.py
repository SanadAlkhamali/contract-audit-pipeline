"""PDF parsing and clause segmentation.

Real extraction via ``pypdf`` - no canned text. Segmentation splits a contract
into numbered clauses so that risk can be scored per clause and cited precisely,
which is what makes the audit trail defensible.
"""

from __future__ import annotations

import io
import re

from contract_audit.observability.logging import get_logger
from contract_audit.state import Clause

log = get_logger("contract_audit.tools.pdf")

# "1. Heading", "1.2 Heading", "Section 4 - Heading", "ARTICLE V."
_CLAUSE_HEADING = re.compile(
    r"^\s*(?:(?:section|article|clause)\s+)?"
    r"(\d+(?:\.\d+)*)\s*[\.\)\-:]?\s+"
    r"([A-Z][^\n]{2,80})$",
    re.IGNORECASE | re.MULTILINE,
)


def extract_text(pdf_bytes: bytes) -> str:
    """Extract all text from a PDF. Raises if the file is unreadable."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf_bytes))
    pages = []
    for index, page in enumerate(reader.pages):
        try:
            pages.append(page.extract_text() or "")
        except Exception as exc:  # noqa: BLE001 - one bad page must not kill the audit
            log.warning("pdf_page_extract_failed", page=index, error=str(exc)[:200])
            pages.append("")

    text = "\n".join(pages)
    log.info("pdf_extracted", pages=len(reader.pages), characters=len(text))
    if not text.strip():
        raise ValueError("PDF produced no extractable text (scanned image? OCR required)")
    return text


def segment_clauses(text: str, *, max_clauses: int = 40) -> list[Clause]:
    """Split contract text into numbered clauses.

    Falls back to paragraph splitting when a contract carries no numbering, so
    an unusual layout degrades to coarser clauses instead of returning nothing.
    """
    matches = list(_CLAUSE_HEADING.finditer(text))
    clauses: list[Clause] = []

    if matches:
        for i, match in enumerate(matches):
            start = match.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            body = text[start:end].strip()
            if not body:
                continue
            clauses.append(
                Clause(
                    clause_id=match.group(1),
                    heading=match.group(2).strip(),
                    text=body,
                )
            )
    else:
        log.warning("pdf_no_numbered_clauses", falling_back_to="paragraph_split")
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if len(p.strip()) > 80]
        clauses = [
            Clause(clause_id=str(i + 1), heading=f"Paragraph {i + 1}", text=para)
            for i, para in enumerate(paragraphs)
        ]

    if len(clauses) > max_clauses:
        log.warning("pdf_clause_cap_applied", found=len(clauses), cap=max_clauses)
        clauses = clauses[:max_clauses]

    log.info("clauses_segmented", count=len(clauses))
    return clauses


_VENDOR_PATTERNS = (
    # "... and Acme Ltd (the 'Vendor')" - the party label is the reliable anchor,
    # since either party name may appear first in the preamble.
    # \s inside the class matters: extracted PDF text wraps party names across lines.
    re.compile(
        r"\band\s+([A-Z][\w&\.\-,\s]{2,70}?)\s*\(\s*(?:the\s*)?['‘’\"“”]?"
        r"(?:Vendor|Supplier|Contractor)",
        re.IGNORECASE,
    ),
    re.compile(r"vendor\s*(?:name)?\s*[:\-]\s*([A-Z][\w&\.\- ]{2,60})", re.IGNORECASE),
    re.compile(r"supplier\s*[:\-]\s*([A-Z][\w&\.\- ]{2,60})", re.IGNORECASE),
)


def detect_vendor(text: str) -> str:
    """Best-effort vendor name extraction from the contract preamble."""
    head = text[:2500]
    for pattern in _VENDOR_PATTERNS:
        match = pattern.search(head)
        if match:
            name = match.group(1).strip().rstrip(".,;")
            name = re.sub(r"\s+", " ", name)
            if name:
                return name
    return "UNKNOWN"
