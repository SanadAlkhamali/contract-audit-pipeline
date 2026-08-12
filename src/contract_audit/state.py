"""Shared state and structured message types for the contract audit graph.

``AuditState`` is the single shared object every node reads from and writes to —
the "digital scratchpad" of the state graph. Agents never call each other
directly; they communicate by appending typed ``AgentMessage`` records and by
filling typed slots on this state.
"""

from __future__ import annotations

import operator
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Literal, TypedDict

from langgraph.graph.message import add_messages
from pydantic import BaseModel, Field, field_validator


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------
# Enumerations
# --------------------------------------------------------------------------


class RiskLevel(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

    @property
    def rank(self) -> int:
        return {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}[self.value]


class AgentRole(str, Enum):
    """Named, distinct responsibilities. One role per specialist agent."""

    COORDINATOR = "coordinator"
    INTAKE = "intake"
    POLICY_RESEARCH = "policy_research"
    RISK_ANALYST = "risk_analyst"
    COMPLIANCE_REVIEWER = "compliance_reviewer"
    AUDIT_LEDGER = "audit_ledger"
    GUARDRAIL = "guardrail"
    HUMAN = "human"


class GuardrailAction(str, Enum):
    ALLOW = "allow"
    MASK = "mask"
    BLOCK = "block"


# --------------------------------------------------------------------------
# Structured message envelope (how agents talk to each other)
# --------------------------------------------------------------------------


class AgentMessage(BaseModel):
    """A structured message passed between agents through shared state.

    This is deliberately *not* free-form chat: sender, recipient and intent are
    explicit so the coordination strategy is auditable after the fact.
    """

    sender: AgentRole
    recipient: AgentRole
    intent: str = Field(description="Short machine-readable purpose, e.g. 'handoff'")
    content: str
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: str = Field(default_factory=_utc_now)

    def render(self) -> str:
        return f"[{self.sender.value} -> {self.recipient.value}] {self.intent}: {self.content}"


# --------------------------------------------------------------------------
# Domain models
# --------------------------------------------------------------------------


class Clause(BaseModel):
    """One extracted contract clause."""

    clause_id: str
    heading: str = ""
    text: str

    @field_validator("text")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("clause text must not be empty")
        return v.strip()


class PolicyHit(BaseModel):
    """A corporate policy retrieved as relevant to a clause."""

    policy_id: str
    title: str
    excerpt: str
    score: float = 0.0
    clause_id: str = ""


class Finding(BaseModel):
    """A single risk finding against one clause, with its policy citation."""

    clause_id: str
    risk_level: RiskLevel
    issue: str
    rationale: str
    policy_citations: list[str] = Field(default_factory=list)
    recommendation: str = ""


class RiskReport(BaseModel):
    """The analyst's structured output. Schema-validated before it can proceed."""

    contract_id: str
    vendor_name: str = "UNKNOWN"
    overall_risk: RiskLevel = RiskLevel.LOW
    findings: list[Finding] = Field(default_factory=list)
    summary: str = ""
    generated_at: str = Field(default_factory=_utc_now)

    def recompute_overall(self) -> RiskLevel:
        """Overall risk is the maximum clause-level risk. Never guessed."""
        if not self.findings:
            self.overall_risk = RiskLevel.LOW
        else:
            self.overall_risk = max(
                (f.risk_level for f in self.findings), key=lambda r: r.rank
            )
        return self.overall_risk

    def requires_human_approval(self) -> bool:
        """HIGH and CRITICAL contracts may never auto-approve."""
        return self.overall_risk.rank >= RiskLevel.HIGH.rank


class ReviewVerdict(BaseModel):
    """The reviewer agent's self-critique output (Reflexion pattern)."""

    verdict: Literal["approve", "revise"]
    feedback: str = ""
    unsupported_findings: list[str] = Field(default_factory=list)


class GuardrailEvent(BaseModel):
    """An enforcement decision made by a guardrail. Always logged."""

    guardrail: str
    action: GuardrailAction
    threat_type: str = ""
    detail: str = ""
    evidence: str = Field(default="", description="Matched span, truncated")
    stage: str = ""
    timestamp: str = Field(default_factory=_utc_now)


class ToolCallRecord(BaseModel):
    """One real tool invocation, captured for observability."""

    tool: str
    args_digest: str = ""
    status: Literal["ok", "error"] = "ok"
    latency_ms: float = 0.0
    detail: str = ""
    timestamp: str = Field(default_factory=_utc_now)


class ApprovalDecision(BaseModel):
    """The human reviewer's decision, supplied when the graph resumes."""

    decision: Literal["approve", "reject"]
    reviewer: str = "unknown"
    note: str = ""
    decided_at: str = Field(default_factory=_utc_now)


# --------------------------------------------------------------------------
# The shared graph state
# --------------------------------------------------------------------------


def _merge_dict(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    return {**left, **right}


class AuditState(TypedDict, total=False):
    """Shared state read and updated by every node in the graph.

    Fields annotated with ``operator.add`` accumulate across nodes (append-only
    history); plain fields are overwritten by whichever node owns them.
    """

    # --- Request context ---
    thread_id: str
    contract_uri: str
    contract_id: str
    requester: str
    user_request: str

    # --- Intake output ---
    raw_text: str
    clauses: list[Clause]
    vendor_name: str

    # --- Research output ---
    retrieved_policies: list[PolicyHit]
    research_notes: str
    tool_iters: int
    # ReAct scratchpad for the researcher's Thought/Action/Observation cycle.
    # Kept separate from `messages` (which carries our own AgentMessage envelopes)
    # because ToolNode operates on LangChain message objects.
    research_messages: Annotated[list[Any], add_messages]

    # --- Analysis / review ---
    risk_report: RiskReport | None
    review_feedback: Annotated[list[str], operator.add]
    review_verdict: str
    revision_count: int

    # --- Security ---
    guardrail_events: Annotated[list[GuardrailEvent], operator.add]
    blocked: bool
    block_reason: str

    # --- Human-in-the-loop ---
    approval_decision: ApprovalDecision | None
    awaiting_approval: bool

    # --- Routing ---
    next_agent: str
    status: str

    # --- Observability ---
    messages: Annotated[list[AgentMessage], operator.add]
    tool_calls: Annotated[list[ToolCallRecord], operator.add]
    errors: Annotated[list[str], operator.add]
    llm_calls: int
    cost_usd: float
    prompt_tokens: int
    completion_tokens: int
    fallback_used: bool
    started_at: str
    latency_ms: float

    # --- Final artefacts ---
    ledger_entry_id: str
    report_uri: str


def new_state(
    *,
    thread_id: str,
    contract_uri: str,
    requester: str = "operations",
    user_request: str = "Audit this vendor contract for compliance risk.",
) -> AuditState:
    """Build a fully-initialised state object for a new audit run."""
    return AuditState(
        thread_id=thread_id,
        contract_uri=contract_uri,
        contract_id="",
        requester=requester,
        user_request=user_request,
        raw_text="",
        clauses=[],
        vendor_name="",
        retrieved_policies=[],
        research_notes="",
        tool_iters=0,
        research_messages=[],
        risk_report=None,
        review_feedback=[],
        review_verdict="",
        revision_count=0,
        guardrail_events=[],
        blocked=False,
        block_reason="",
        approval_decision=None,
        awaiting_approval=False,
        next_agent="",
        status="initialised",
        messages=[],
        tool_calls=[],
        errors=[],
        llm_calls=0,
        cost_usd=0.0,
        prompt_tokens=0,
        completion_tokens=0,
        fallback_used=False,
        started_at=_utc_now(),
        latency_ms=0.0,
        ledger_entry_id="",
        report_uri="",
    )
