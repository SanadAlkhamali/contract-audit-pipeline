"""FastAPI service.

The HTTP face of the pipeline, and the deployable unit in docker-compose:

    POST /contracts/upload        upload a PDF into the simulated cloud bucket
    POST /contracts/audit         start an audit (pauses at approval if HIGH+)
    GET  /audits/{thread_id}      inspect a run, including a paused one
    POST /audits/{thread_id}/decision   resume a paused run with a decision
    GET  /ledger                  list audit records and verify the hash chain
    GET  /healthz                 liveness and dependency status
    GET  /metrics                 Prometheus exposition, scraped by the container

The approval endpoints exist because the graph's interrupt is durable: a run can
pause here, the process can be redeployed, and the decision can arrive hours
later against the same thread id.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse, Response
from langgraph.types import Command
from prometheus_client import CONTENT_TYPE_LATEST
from pydantic import BaseModel, Field

from contract_audit import __version__
from contract_audit.config import get_settings
from contract_audit.graph import compile_graph
from contract_audit.observability import metrics
from contract_audit.observability.logging import bind_run, clear_run, get_logger
from contract_audit.observability.tracing import configure_tracing
from contract_audit.state import new_state
from contract_audit.tools.ledger import AuditLedger
from contract_audit.tools.policy_rag import get_policy_index
from contract_audit.tools.storage import get_object_store

log = get_logger("contract_audit.api")

app = FastAPI(
    title="Contract Audit & Vendor Compliance Pipeline",
    version=__version__,
    description=(
        "Multi-agent contract compliance auditing with enforced guardrails, "
        "durable checkpoints and human-in-the-loop approval."
    ),
)

_GRAPH = None


def graph():
    """Compile the graph once per process."""
    global _GRAPH
    if _GRAPH is None:
        get_settings().ensure_dirs()
        configure_tracing()
        _GRAPH = compile_graph()
    return _GRAPH


def _config(thread_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": 60}


# --------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------


class AuditRequest(BaseModel):
    contract_uri: str = Field(description="Bucket key, s3:// uri, or local path")
    requester: str = "operations"
    user_request: str = "Audit this vendor contract for compliance risk."
    thread_id: str = ""


class DecisionRequest(BaseModel):
    decision: Literal["approve", "reject"]
    reviewer: str = "compliance-officer"
    note: str = ""


# --------------------------------------------------------------------------
# Operational endpoints
# --------------------------------------------------------------------------


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    """Liveness plus a real check of each dependency."""
    settings = get_settings()
    checks: dict[str, Any] = {}

    try:
        store = get_object_store()
        store.list_keys("")
        checks["object_store"] = {"ok": True, "driver": store.scheme}
    except Exception as exc:  # noqa: BLE001
        checks["object_store"] = {"ok": False, "error": str(exc)[:200]}

    try:
        index = get_policy_index()
        checks["policy_index"] = {
            "ok": True,
            "backend": index.backend_name,
            "policies": len(index.policy_ids),
        }
    except Exception as exc:  # noqa: BLE001
        checks["policy_index"] = {"ok": False, "error": str(exc)[:200]}

    try:
        ledger = AuditLedger()
        intact, detail = ledger.verify_chain()
        checks["ledger"] = {"ok": intact, "entries": ledger.count(), "detail": detail}
    except Exception as exc:  # noqa: BLE001
        checks["ledger"] = {"ok": False, "error": str(exc)[:200]}

    checks["llm"] = {
        "ok": settings.llm_available,
        "primary": settings.groq_primary_model,
        "fallback": settings.groq_fallback_model,
        "note": "offline deterministic tier available regardless",
    }

    healthy = all(check.get("ok") for key, check in checks.items() if key != "llm")
    return {"status": "ok" if healthy else "degraded", "version": __version__, "checks": checks}


@app.get("/metrics")
def prometheus_metrics() -> Response:
    """Prometheus exposition endpoint scraped by the prometheus container."""
    return Response(content=metrics.render(), media_type=CONTENT_TYPE_LATEST)


# --------------------------------------------------------------------------
# Contract endpoints
# --------------------------------------------------------------------------


@app.post("/contracts/upload")
def upload_contract(file: UploadFile = File(...)) -> dict[str, Any]:
    """Upload a contract PDF into the simulated cloud bucket."""
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="only .pdf uploads are accepted")

    data = file.file.read()
    key = f"incoming/{file.filename}"
    uri = get_object_store().put(key, data, content_type="application/pdf")
    log.info("contract_uploaded", key=key, bytes=len(data))
    return {"key": key, "uri": uri, "bytes": len(data)}


@app.post("/contracts/audit")
def start_audit(request: AuditRequest) -> dict[str, Any]:
    """Run an audit. Returns either a final result or a pending approval."""
    thread_id = request.thread_id or f"audit-{uuid.uuid4().hex[:10]}"
    bind_run(thread_id, request.contract_uri)
    metrics.ACTIVE_RUNS.inc()

    try:
        state = new_state(
            thread_id=thread_id,
            contract_uri=request.contract_uri,
            requester=request.requester,
            user_request=request.user_request,
        )
        result = graph().invoke(state, _config(thread_id))
    except Exception as exc:  # noqa: BLE001
        log.error("audit_failed", error=f"{type(exc).__name__}: {exc}"[:400])
        metrics.record_run(outcome="error")
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
    finally:
        metrics.ACTIVE_RUNS.dec()
        clear_run()

    if "__interrupt__" in result:
        return {
            "thread_id": thread_id,
            "state": "awaiting_human_approval",
            "approval_request": result["__interrupt__"][0].value,
        }

    return {"thread_id": thread_id, "state": "completed", "result": _serialise(result)}


@app.get("/audits/{thread_id}")
def get_audit(thread_id: str) -> dict[str, Any]:
    """Inspect a run - completed, paused, or in progress."""
    snapshot = graph().get_state(_config(thread_id))
    if not snapshot.values:
        raise HTTPException(status_code=404, detail=f"no run with thread id {thread_id!r}")

    return {
        "thread_id": thread_id,
        "next": list(snapshot.next),
        "checkpointed_at": snapshot.created_at,
        "awaiting_approval": bool(snapshot.next and "human_approval" in snapshot.next),
        "result": _serialise(snapshot.values),
    }


@app.post("/audits/{thread_id}/decision")
def submit_decision(thread_id: str, decision: DecisionRequest) -> dict[str, Any]:
    """Resume a paused run by supplying the human decision."""
    snapshot = graph().get_state(_config(thread_id))
    if not snapshot.values:
        raise HTTPException(status_code=404, detail=f"no run with thread id {thread_id!r}")
    if not snapshot.next:
        raise HTTPException(status_code=409, detail="run already complete")

    bind_run(thread_id)
    try:
        result = graph().invoke(
            Command(resume=decision.model_dump()),
            _config(thread_id),
        )
    finally:
        clear_run()

    return {"thread_id": thread_id, "state": "completed", "result": _serialise(result)}


@app.get("/ledger")
def list_ledger(verify: bool = True) -> dict[str, Any]:
    """List the immutable audit trail and optionally verify its hash chain."""
    ledger = AuditLedger()
    rows = [
        {
            "seq": row["seq"],
            "entry_id": row["entry_id"],
            "contract_id": row["contract_id"],
            "vendor_name": row["vendor_name"],
            "overall_risk": row["overall_risk"],
            "findings_count": row["findings_count"],
            "decision": row["decision"],
            "reviewer": row["reviewer"],
            "cost_usd": row["cost_usd"],
            "created_at": row["created_at"],
            "entry_hash": row["entry_hash"],
            "prev_hash": row["prev_hash"],
        }
        for row in ledger.all_entries()
    ]

    payload: dict[str, Any] = {"count": len(rows), "entries": rows}
    if verify:
        intact, detail = ledger.verify_chain()
        payload["chain"] = {"intact": intact, "detail": detail}
    return payload


@app.get("/", response_class=PlainTextResponse)
def index() -> str:
    return (
        f"Contract Audit & Vendor Compliance Pipeline v{__version__}\n"
        "See /docs for the interactive API, /healthz for status, /metrics for Prometheus.\n"
    )


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _serialise(state: dict[str, Any]) -> dict[str, Any]:
    """Reduce graph state to a JSON-safe response body."""
    report = state.get("risk_report")
    decision = state.get("approval_decision")

    return {
        "status": state.get("status"),
        "contract_id": state.get("contract_id"),
        "contract_uri": state.get("contract_uri"),
        "vendor_name": state.get("vendor_name"),
        "blocked": bool(state.get("blocked")),
        "block_reason": state.get("block_reason", ""),
        "revisions": int(state.get("revision_count", 0)),
        "llm_calls": int(state.get("llm_calls", 0)),
        "cost_usd": round(float(state.get("cost_usd", 0.0)), 6),
        "fallback_used": bool(state.get("fallback_used")),
        "ledger_entry_id": state.get("ledger_entry_id", ""),
        "report_uri": state.get("report_uri", ""),
        "risk_report": report.model_dump(mode="json") if report is not None else None,
        "approval_decision": decision.model_dump(mode="json") if decision is not None else None,
        "guardrail_events": [
            event.model_dump(mode="json") for event in state.get("guardrail_events", [])
        ],
        "tool_calls": [call.model_dump(mode="json") for call in state.get("tool_calls", [])],
        "agent_messages": [
            message.model_dump(mode="json") for message in state.get("messages", [])
        ],
        "errors": state.get("errors", []),
    }
