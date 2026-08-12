"""Audit ledger agent - role: commit the immutable record.

Runs only after a human decision. Writes the hash-chained ledger row and archives
the masked report JSON to object storage, so the audit trail exists in two places:
a tamper-evident database and the simulated cloud bucket.

Reasoning pattern: tool execution. Nothing here is a judgement call - by this
point every decision has already been made and reviewed.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any

from contract_audit.agents.base import agent_node, emit, tool_record
from contract_audit.guardrails.pii import PIIMasker
from contract_audit.observability import metrics
from contract_audit.observability.logging import get_logger
from contract_audit.state import AgentRole, ApprovalDecision, AuditState, RiskReport
from contract_audit.tools.ledger import AuditLedger
from contract_audit.tools.storage import get_object_store

log = get_logger("contract_audit.agents.ledger")


@agent_node("audit_ledger")
def audit_ledger_agent(state: AuditState) -> dict[str, Any]:
    """Persist the final decision to the immutable ledger and object storage."""
    report: RiskReport | None = state.get("risk_report")
    decision: ApprovalDecision | None = state.get("approval_decision")
    thread_id = state.get("thread_id", "")
    contract_id = state.get("contract_id", "UNKNOWN")
    tool_calls = []

    if report is None or decision is None:
        log.error(
            "ledger_precondition_failed",
            has_report=report is not None,
            has_decision=decision is not None,
        )
        return {
            "status": "ledger_failed",
            "errors": ["ledger agent requires both a risk report and a human decision"],
        }

    started_at = state.get("started_at", "")
    latency_ms = 0.0
    if started_at:
        try:
            began = datetime.fromisoformat(started_at)
            latency_ms = (datetime.now(timezone.utc) - began).total_seconds() * 1000
        except ValueError:
            latency_ms = 0.0

    # Everything committed to the trail is masked: the ledger is read by people.
    masker = PIIMasker()
    payload = masker.mask_object(
        {
            "report": report.model_dump(mode="json"),
            "decision": decision.model_dump(mode="json"),
            "research_notes": state.get("research_notes", "")[:2000],
            "policies_cited": sorted(
                {pid for f in report.findings for pid in f.policy_citations}
            ),
            "revisions": int(state.get("revision_count", 0)),
            "guardrail_events": [
                event.model_dump(mode="json") for event in state.get("guardrail_events", [])
            ],
            "llm_calls": int(state.get("llm_calls", 0)),
            "fallback_used": bool(state.get("fallback_used")),
            "tool_calls": [call.model_dump(mode="json") for call in state.get("tool_calls", [])],
        }
    )

    ledger = AuditLedger()
    started = time.perf_counter()
    entry = ledger.append(
        thread_id=thread_id,
        contract_id=contract_id,
        contract_uri=state.get("contract_uri", ""),
        vendor_name=report.vendor_name,
        overall_risk=report.overall_risk.value,
        findings_count=len(report.findings),
        decision=decision.decision,
        reviewer=decision.reviewer,
        note=decision.note,
        payload=payload,
        latency_ms=latency_ms,
        cost_usd=float(state.get("cost_usd", 0.0)),
        llm_calls=int(state.get("llm_calls", 0)),
    )
    tool_calls.append(
        tool_record(
            "ledger.append",
            latency_ms=(time.perf_counter() - started) * 1000,
            detail=f"{entry.entry_id} seq={entry.seq}",
        )
    )

    # Archive the report alongside the contract in the simulated cloud bucket.
    report_uri = ""
    try:
        started = time.perf_counter()
        key = f"audits/{contract_id}/{entry.entry_id}.json"
        report_uri = get_object_store().put(
            key,
            json.dumps(payload, indent=2, default=str).encode("utf-8"),
            content_type="application/json",
        )
        tool_calls.append(
            tool_record(
                "object_store.put",
                latency_ms=(time.perf_counter() - started) * 1000,
                detail=key,
            )
        )
    except Exception as exc:  # noqa: BLE001 - the ledger row is the system of record
        log.warning("report_archive_failed", error=str(exc)[:200])
        tool_calls.append(tool_record("object_store.put", status="error", detail=str(exc)[:200]))

    intact, detail = ledger.verify_chain()
    metrics.record_run(
        outcome=f"completed_{decision.decision}",
        cost_usd=float(state.get("cost_usd", 0.0)),
        latency_ms=latency_ms,
    )

    log.info(
        "audit_committed",
        entry_id=entry.entry_id,
        seq=entry.seq,
        decision=decision.decision,
        reviewer=decision.reviewer,
        overall_risk=report.overall_risk.value,
        chain_intact=intact,
        chain_detail=detail,
        report_uri=report_uri,
        total_cost_usd=round(float(state.get("cost_usd", 0.0)), 6),
        total_latency_ms=round(latency_ms, 1),
    )

    return {
        "ledger_entry_id": entry.entry_id,
        "report_uri": report_uri,
        "status": f"completed_{decision.decision}",
        "latency_ms": latency_ms,
        "tool_calls": tool_calls,
        "messages": [
            emit(
                AgentRole.AUDIT_LEDGER,
                AgentRole.COORDINATOR,
                "committed",
                f"Audit {entry.entry_id} committed to the immutable ledger "
                f"(decision: {decision.decision}, chain: {detail}).",
                entry_id=entry.entry_id,
                seq=entry.seq,
                chain_intact=intact,
                report_uri=report_uri,
            )
        ],
    }
