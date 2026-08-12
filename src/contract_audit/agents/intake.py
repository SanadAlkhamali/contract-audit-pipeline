"""Intake agent - role: document acquisition and structuring.

Pulls the contract out of the simulated cloud bucket, extracts its text, detects
the counterparty, and segments it into numbered clauses. Every downstream agent
works from this structured output rather than from raw bytes.

Reasoning pattern: tool execution (no LLM involved - this is deterministic work,
and using a model here would add cost and nondeterminism for no benefit).
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

from contract_audit.agents.base import agent_node, emit, tool_record
from contract_audit.observability.logging import get_logger
from contract_audit.state import AgentRole, AuditState
from contract_audit.tools.pdf import detect_vendor, extract_text, segment_clauses
from contract_audit.tools.storage import get_object_store, parse_uri

log = get_logger("contract_audit.agents.intake")


def _load_bytes(contract_uri: str) -> tuple[bytes, str]:
    """Fetch the contract from object storage or the local filesystem."""
    from pathlib import Path

    scheme, key = parse_uri(contract_uri)

    if scheme == "s3":
        return get_object_store().get(key), "object_store.get"
    if scheme == "file":
        return Path(key).read_bytes(), "filesystem.read"

    path = Path(contract_uri)
    if path.exists():
        return path.read_bytes(), "filesystem.read"

    # Bare key: try the configured bucket.
    return get_object_store().get(contract_uri), "object_store.get"


@agent_node("intake")
def intake_agent(state: AuditState) -> dict[str, Any]:
    """Fetch, parse and segment the contract."""
    contract_uri = state["contract_uri"]
    tool_calls = []

    started = time.perf_counter()
    data, tool_name = _load_bytes(contract_uri)
    tool_calls.append(
        tool_record(
            tool_name,
            latency_ms=(time.perf_counter() - started) * 1000,
            detail=f"{len(data)} bytes from {contract_uri}",
        )
    )

    contract_id = f"CTR-{hashlib.sha256(data).hexdigest()[:10].upper()}"

    started = time.perf_counter()
    text = extract_text(data)
    tool_calls.append(
        tool_record(
            "pdf.extract_text",
            latency_ms=(time.perf_counter() - started) * 1000,
            detail=f"{len(text)} characters",
        )
    )

    started = time.perf_counter()
    clauses = segment_clauses(text)
    tool_calls.append(
        tool_record(
            "pdf.segment_clauses",
            latency_ms=(time.perf_counter() - started) * 1000,
            detail=f"{len(clauses)} clauses",
        )
    )

    vendor = detect_vendor(text)

    log.info(
        "intake_complete",
        contract_id=contract_id,
        vendor=vendor,
        clauses=len(clauses),
        characters=len(text),
    )

    return {
        "contract_id": contract_id,
        "raw_text": text,
        "clauses": clauses,
        "vendor_name": vendor,
        "status": "intake_complete",
        "tool_calls": tool_calls,
        "messages": [
            emit(
                AgentRole.INTAKE,
                AgentRole.COORDINATOR,
                "handoff",
                f"Parsed {len(clauses)} clauses from contract {contract_id} "
                f"(vendor: {vendor}).",
                contract_id=contract_id,
                clause_count=len(clauses),
                vendor=vendor,
            )
        ],
    }
