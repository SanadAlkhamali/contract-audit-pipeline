"""Graph topology, conditional routing, and loop-termination tests."""

from __future__ import annotations

from contract_audit.agents.coordinator import decide_route
from contract_audit.graph import (
    build_graph,
    route_after_approval,
    route_after_guardrail,
    route_after_output_guardrail,
    route_from_coordinator,
)
from contract_audit.state import ApprovalDecision, Finding, RiskLevel, RiskReport


# --------------------------------------------------------------------------
# Topology
# --------------------------------------------------------------------------


def test_graph_contains_every_expected_node():
    nodes = set(build_graph().nodes)
    expected = {
        "input_guardrail",
        "intake",
        "document_guardrail",
        "coordinator",
        "policy_research",
        "research_tools",
        "risk_analyst",
        "compliance_reviewer",
        "output_guardrail",
        "human_approval",
        "auto_approve",
        "audit_ledger",
        "quarantine",
    }
    assert expected <= nodes


def test_graph_compiles_and_has_both_loops():
    """The ReAct and Reflexion cycles must both be present as real edges."""
    mermaid = build_graph().compile().get_graph().draw_mermaid()

    # LOOP 1: ReAct
    assert "policy_research -.-> research_tools" in mermaid
    assert "research_tools --> policy_research" in mermaid
    # LOOP 2: Reflexion runs back through the supervisor
    assert "compliance_reviewer --> coordinator" in mermaid
    assert "coordinator -.-> risk_analyst" in mermaid


# --------------------------------------------------------------------------
# Conditional edges
# --------------------------------------------------------------------------


def test_guardrail_edge_routes_blocked_runs_to_quarantine(base_state):
    base_state["blocked"] = True
    assert route_after_guardrail(base_state) == "quarantine"

    base_state["blocked"] = False
    assert route_after_guardrail(base_state) == "continue"


def test_coordinator_edge_follows_the_supervisor_decision(base_state):
    for route in ("policy_research", "risk_analyst", "compliance_reviewer", "output_guardrail"):
        base_state["next_agent"] = route
        assert route_from_coordinator(base_state) == route

    base_state["next_agent"] = "abort"
    assert route_from_coordinator(base_state) == "quarantine"

    base_state["next_agent"] = "nonsense"
    assert route_from_coordinator(base_state) == "quarantine"


def test_approval_edge_is_driven_by_risk_level(base_state, report):
    base_state["risk_report"] = report  # CRITICAL
    assert route_after_output_guardrail(base_state) == "human_approval"

    report.findings[0].risk_level = RiskLevel.LOW
    report.recompute_overall()
    assert route_after_output_guardrail(base_state) == "auto_approve"


def test_rejected_run_never_reaches_the_ledger(base_state):
    base_state["approval_decision"] = ApprovalDecision(decision="reject", reviewer="officer")
    assert route_after_approval(base_state) == "quarantine"

    base_state["approval_decision"] = ApprovalDecision(decision="approve", reviewer="officer")
    assert route_after_approval(base_state) == "audit_ledger"


# --------------------------------------------------------------------------
# Supervisor routing and loop bounds
# --------------------------------------------------------------------------


def test_supervisor_routes_through_the_full_lifecycle(base_state):
    assert decide_route(base_state) == "policy_research"

    base_state["retrieved_policies"] = ["policy"]
    assert decide_route(base_state) == "risk_analyst"

    base_state["risk_report"] = RiskReport(contract_id="C")
    assert decide_route(base_state) == "compliance_reviewer"

    base_state["review_verdict"] = "approve"
    assert decide_route(base_state) == "output_guardrail"


def test_reflexion_loop_sends_revisions_back_to_the_analyst(base_state):
    base_state["retrieved_policies"] = ["p"]
    base_state["risk_report"] = RiskReport(contract_id="C")
    base_state["review_verdict"] = "revise"
    base_state["revision_count"] = 1

    assert decide_route(base_state) == "risk_analyst"


def test_reflexion_loop_terminates_at_the_revision_cap(base_state):
    """Past the cap the run must move on rather than loop forever."""
    from contract_audit.config import get_settings

    base_state["retrieved_policies"] = ["p"]
    base_state["risk_report"] = RiskReport(contract_id="C")
    base_state["review_verdict"] = "revise"
    base_state["revision_count"] = get_settings().max_revisions + 1

    assert decide_route(base_state) == "output_guardrail"


def test_budget_exhaustion_aborts_the_run(base_state):
    from contract_audit.config import get_settings

    base_state["retrieved_policies"] = ["p"]
    base_state["cost_usd"] = get_settings().budget_usd_per_run + 1
    assert decide_route(base_state) == "abort"


def test_research_is_not_retried_when_it_returned_nothing(base_state):
    """A contract with no policy matches must not loop the researcher forever."""
    base_state["retrieved_policies"] = []
    base_state["status"] = "research_complete"
    assert decide_route(base_state) == "risk_analyst"


def test_empty_contract_aborts(base_state):
    base_state["clauses"] = []
    assert decide_route(base_state) == "abort"


def test_finding_severity_drives_overall_risk():
    report = RiskReport(
        contract_id="C",
        findings=[
            Finding(clause_id="1", risk_level=RiskLevel.LOW, issue="a", rationale="b"),
            Finding(clause_id="2", risk_level=RiskLevel.HIGH, issue="c", rationale="d"),
            Finding(clause_id="3", risk_level=RiskLevel.MEDIUM, issue="e", rationale="f"),
        ],
    )
    assert report.recompute_overall() is RiskLevel.HIGH
