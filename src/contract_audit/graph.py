"""The audit state graph.

Topology (nodes are actions, edges are routing paths, ``AuditState`` is the
shared state every node reads and writes):

    START
      -> input_guardrail
           |= blocked ------------------------------> quarantine -> END
           `= clean --------------------------------> intake
      -> intake
      -> document_guardrail
           |= blocked (indirect injection) ---------> quarantine -> END
           `= clean --------------------------------> coordinator
      -> coordinator                      [supervisor: hierarchical delegation]
           |= research ----------------------------> policy_research
           |= analyze -----------------------------> risk_analyst
           |= review ------------------------------> compliance_reviewer
           |= finalize ----------------------------> output_guardrail
           `= abort -------------------------------> quarantine -> END
      -> policy_research
           |= tool call requested -----------------> research_tools --> policy_research
           `= done --------------------------------> coordinator      [LOOP 1: ReAct]
      -> risk_analyst -----------------------------> coordinator
      -> compliance_reviewer ----------------------> coordinator       [LOOP 2: Reflexion]
      -> output_guardrail
           |= risk >= HIGH ------------------------> human_approval
           `= risk <  HIGH ------------------------> auto_approve
      -> human_approval                             [interrupt(): graph suspends]
           |= approved ----------------------------> audit_ledger -> END
           `= rejected ----------------------------> quarantine   -> END
      -> auto_approve -----------------------------> audit_ledger -> END

Both loops are bounded, which is what makes the graph provably terminating:

* **LOOP 1 (ReAct)** ends when the researcher stops requesting tools, or when
  ``max_tool_iters`` is hit and the tools are unbound from the model.
* **LOOP 2 (Reflexion)** ends when the reviewer approves, or when
  ``max_revisions`` is hit and the report proceeds flagged.

A third global bound - the per-run cost budget - lets the coordinator abort any
run that becomes expensive regardless of which loop it is in.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Literal

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from contract_audit.agents.coordinator import coordinator_agent
from contract_audit.agents.gatekeeper import (
    document_guardrail_node,
    input_guardrail_node,
    output_guardrail_node,
    quarantine_node,
)
from contract_audit.agents.hitl import auto_approve_node, human_approval_node
from contract_audit.agents.intake import intake_agent
from contract_audit.agents.ledger_agent import audit_ledger_agent
from contract_audit.agents.policy_research import RESEARCH_TOOLS, policy_research_agent
from contract_audit.agents.reviewer import compliance_reviewer_agent
from contract_audit.agents.risk_analyst import risk_analyst_agent
from contract_audit.config import get_settings
from contract_audit.observability.logging import get_logger
from contract_audit.state import (
    AgentMessage,
    AgentRole,
    ApprovalDecision,
    AuditState,
    Clause,
    Finding,
    GuardrailAction,
    GuardrailEvent,
    PolicyHit,
    ReviewVerdict,
    RiskLevel,
    RiskReport,
    ToolCallRecord,
)

log = get_logger("contract_audit.graph")

RESEARCH_MESSAGES_KEY = "research_messages"


# --------------------------------------------------------------------------
# Conditional edge functions
# --------------------------------------------------------------------------


def route_after_guardrail(state: AuditState) -> Literal["quarantine", "continue"]:
    """Block or proceed, for both the input and document guardrails."""
    return "quarantine" if state.get("blocked") else "continue"


def route_from_coordinator(
    state: AuditState,
) -> Literal["policy_research", "risk_analyst", "compliance_reviewer", "output_guardrail", "quarantine"]:
    """Follow the supervisor's delegation decision."""
    route = state.get("next_agent", "")
    if route == "abort":
        return "quarantine"
    if route in {"policy_research", "risk_analyst", "compliance_reviewer", "output_guardrail"}:
        return route  # type: ignore[return-value]
    return "quarantine"


def route_research(state: AuditState) -> Literal["research_tools", "coordinator"]:
    """LOOP 1. Delegate to LangGraph's tools_condition on the ReAct scratchpad.

    The scratchpad is empty when the researcher took its deterministic path (no
    model tier available), and ``tools_condition`` raises on an empty message
    list rather than returning a decision. No scratchpad means no pending tool
    call, so control returns to the supervisor.
    """
    if not state.get(RESEARCH_MESSAGES_KEY):
        return "coordinator"
    decision = tools_condition(state, messages_key=RESEARCH_MESSAGES_KEY)
    return "research_tools" if decision == "tools" else "coordinator"


def route_after_output_guardrail(state: AuditState) -> Literal["human_approval", "auto_approve"]:
    """Policy gate: HIGH and CRITICAL contracts may never auto-approve."""
    report: RiskReport | None = state.get("risk_report")
    if report is None:
        return "human_approval"
    return "human_approval" if report.requires_human_approval() else "auto_approve"


def route_after_approval(state: AuditState) -> Literal["audit_ledger", "quarantine"]:
    """Commit on approval; quarantine on rejection so nothing is written."""
    decision = state.get("approval_decision")
    if decision is not None and decision.decision == "approve":
        return "audit_ledger"
    return "quarantine"


# --------------------------------------------------------------------------
# Graph construction
# --------------------------------------------------------------------------


def build_graph() -> StateGraph:
    """Assemble the uncompiled state graph."""
    graph: StateGraph = StateGraph(AuditState)

    # --- nodes: each is an action over the shared state ---
    graph.add_node("input_guardrail", input_guardrail_node)
    graph.add_node("intake", intake_agent)
    graph.add_node("document_guardrail", document_guardrail_node)
    graph.add_node("coordinator", coordinator_agent)
    graph.add_node("policy_research", policy_research_agent)
    graph.add_node(
        "research_tools",
        ToolNode(RESEARCH_TOOLS, messages_key=RESEARCH_MESSAGES_KEY),
    )
    graph.add_node("risk_analyst", risk_analyst_agent)
    graph.add_node("compliance_reviewer", compliance_reviewer_agent)
    graph.add_node("output_guardrail", output_guardrail_node)
    graph.add_node("human_approval", human_approval_node)
    graph.add_node("auto_approve", auto_approve_node)
    graph.add_node("audit_ledger", audit_ledger_agent)
    graph.add_node("quarantine", quarantine_node)

    # --- edges ---
    graph.add_edge(START, "input_guardrail")

    graph.add_conditional_edges(
        "input_guardrail",
        route_after_guardrail,
        {"quarantine": "quarantine", "continue": "intake"},
    )

    graph.add_edge("intake", "document_guardrail")

    graph.add_conditional_edges(
        "document_guardrail",
        route_after_guardrail,
        {"quarantine": "quarantine", "continue": "coordinator"},
    )

    graph.add_conditional_edges(
        "coordinator",
        route_from_coordinator,
        {
            "policy_research": "policy_research",
            "risk_analyst": "risk_analyst",
            "compliance_reviewer": "compliance_reviewer",
            "output_guardrail": "output_guardrail",
            "quarantine": "quarantine",
        },
    )

    # LOOP 1: ReAct. policy_research -> research_tools -> policy_research -> ...
    graph.add_conditional_edges(
        "policy_research",
        route_research,
        {"research_tools": "research_tools", "coordinator": "coordinator"},
    )
    graph.add_edge("research_tools", "policy_research")

    # LOOP 2: Reflexion. The reviewer returns control to the supervisor, which
    # sends the report back to the analyst while a revision is outstanding.
    graph.add_edge("risk_analyst", "coordinator")
    graph.add_edge("compliance_reviewer", "coordinator")

    graph.add_conditional_edges(
        "output_guardrail",
        route_after_output_guardrail,
        {"human_approval": "human_approval", "auto_approve": "auto_approve"},
    )

    graph.add_conditional_edges(
        "human_approval",
        route_after_approval,
        {"audit_ledger": "audit_ledger", "quarantine": "quarantine"},
    )
    graph.add_edge("auto_approve", "audit_ledger")

    graph.add_edge("audit_ledger", END)
    graph.add_edge("quarantine", END)

    return graph


# --------------------------------------------------------------------------
# Compilation with durable checkpointing
# --------------------------------------------------------------------------


def make_serializer() -> JsonPlusSerializer:
    """Serializer that is allowed to restore our own state types.

    LangGraph will refuse to deserialize unregistered custom classes in a future
    version. Declaring them explicitly is both the forward-compatible fix and
    the safer one: only these types may be reconstructed from a checkpoint file,
    so a tampered checkpoint cannot instantiate arbitrary classes.

    The list must be passed to the constructor. ``with_msgpack_allowlist`` is a
    no-op here because the default allowlist is ``True`` ("permit everything,
    but warn"), and merging into ``True`` returns the serializer unchanged.
    """
    return JsonPlusSerializer(
        allowed_msgpack_modules=[
            AgentMessage,
            AgentRole,
            ApprovalDecision,
            Clause,
            Finding,
            GuardrailAction,
            GuardrailEvent,
            PolicyHit,
            ReviewVerdict,
            RiskLevel,
            RiskReport,
            ToolCallRecord,
        ]
    )


def make_checkpointer(db_path: Path | None = None) -> SqliteSaver:
    """Open the SQLite checkpointer used for durability and resumption.

    ``check_same_thread=False`` is required because FastAPI serves requests from
    a thread pool, and a resume may arrive on a different thread than the one
    that created the checkpoint.
    """
    settings = get_settings()
    settings.ensure_dirs()
    path = db_path or settings.checkpoint_db
    connection = sqlite3.connect(str(path), check_same_thread=False)
    return SqliteSaver(connection, serde=make_serializer())


def compile_graph(checkpointer: Any | None = None, *, db_path: Path | None = None):
    """Compile the graph with a durable checkpointer attached.

    Passing ``checkpointer=False`` compiles without persistence, which is only
    useful for isolated unit tests of routing.
    """
    graph = build_graph()

    if checkpointer is False:
        compiled = graph.compile()
        log.info("graph_compiled", checkpointer="none", nodes=len(graph.nodes))
        return compiled

    saver = checkpointer or make_checkpointer(db_path)
    compiled = graph.compile(checkpointer=saver)
    log.info(
        "graph_compiled",
        checkpointer=type(saver).__name__,
        db=str(db_path or get_settings().checkpoint_db),
        nodes=len(graph.nodes),
    )
    return compiled


def render_mermaid() -> str:
    """Return the graph as a Mermaid diagram, for the architecture document."""
    return build_graph().compile().get_graph().draw_mermaid()
