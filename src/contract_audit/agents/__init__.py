"""Role-specialized agents.

Six agents with distinct, named responsibilities, coordinated by hierarchical
delegation. They communicate through structured ``AgentMessage`` envelopes and
typed slots on the shared ``AuditState`` - never by one prompt role-playing
several personas.

| Agent                    | Responsibility                                | Pattern            |
|--------------------------|-----------------------------------------------|--------------------|
| ``coordinator``          | Supervisor; decides which worker runs next    | Hierarchical deleg.|
| ``intake``               | Fetch, parse and segment the contract         | Tool execution     |
| ``policy_research``      | Retrieve applicable corporate policies        | ReAct              |
| ``risk_analyst``         | Score clauses, emit structured RiskReport     | Structured output  |
| ``compliance_reviewer``  | Critique and gate the report                  | Reflexion          |
| ``audit_ledger``         | Commit the immutable audit record             | Tool execution     |
"""

from contract_audit.agents.coordinator import coordinator_agent, decide_route
from contract_audit.agents.gatekeeper import (
    document_guardrail_node,
    input_guardrail_node,
    output_guardrail_node,
    quarantine_node,
)
from contract_audit.agents.intake import intake_agent
from contract_audit.agents.ledger_agent import audit_ledger_agent
from contract_audit.agents.policy_research import RESEARCH_TOOLS, policy_research_agent
from contract_audit.agents.reviewer import compliance_reviewer_agent
from contract_audit.agents.risk_analyst import risk_analyst_agent

__all__ = [
    "RESEARCH_TOOLS",
    "audit_ledger_agent",
    "compliance_reviewer_agent",
    "coordinator_agent",
    "decide_route",
    "document_guardrail_node",
    "input_guardrail_node",
    "intake_agent",
    "output_guardrail_node",
    "policy_research_agent",
    "quarantine_node",
    "risk_analyst_agent",
]
