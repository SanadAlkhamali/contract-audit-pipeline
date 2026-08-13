"""Shared test fixtures.

Tests must not require a network or an API key: every fixture here forces the
deterministic offline tier, so the suite exercises real code paths - graph
routing, guardrail enforcement, ledger integrity - without spending tokens.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from contract_audit.config import get_settings  # noqa: E402
from contract_audit.state import (  # noqa: E402
    Clause,
    Finding,
    RiskLevel,
    RiskReport,
    new_state,
)


@pytest.fixture(autouse=True)
def offline_llm(monkeypatch):
    """Force the offline tier so no test makes a network call."""
    settings = get_settings()
    monkeypatch.setattr(settings, "groq_api_key", "", raising=False)
    get_settings.cache_clear()  # type: ignore[attr-defined]
    monkeypatch.setenv("GROQ_API_KEY", "")
    yield
    get_settings.cache_clear()  # type: ignore[attr-defined]


@pytest.fixture
def tmp_settings(tmp_path, monkeypatch):
    """Redirect all writable paths into a temporary directory."""
    import contract_audit.config as config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "EVIDENCE_DIR", tmp_path / "evidence")
    settings = get_settings()
    settings.ensure_dirs()
    return settings


@pytest.fixture
def clauses() -> list[Clause]:
    return [
        Clause(clause_id="1", heading="PARTIES", text="This agreement is between A and B."),
        Clause(
            clause_id="2",
            heading="DATA PROTECTION",
            text=(
                "The Vendor may store, process and replicate Company data in any "
                "jurisdiction in which the Vendor or its affiliates operate."
            ),
        ),
        Clause(
            clause_id="3",
            heading="LIMITATION OF LIABILITY",
            text=(
                "The Vendor's total aggregate liability shall not exceed one (1) month "
                "of fees actually paid."
            ),
        ),
    ]


@pytest.fixture
def report(clauses) -> RiskReport:
    r = RiskReport(
        contract_id="CTR-TEST",
        vendor_name="Test Vendor Ltd",
        findings=[
            Finding(
                clause_id="2",
                risk_level=RiskLevel.CRITICAL,
                issue="Unrestricted cross-border data transfer",
                rationale="Clause 2 permits storage in any jurisdiction.",
                policy_citations=["POL-001"],
            )
        ],
        summary="One critical data protection issue.",
    )
    r.recompute_overall()
    return r


@pytest.fixture
def base_state(clauses):
    state = new_state(thread_id="test-thread", contract_uri="test.pdf")
    state["clauses"] = clauses
    state["contract_id"] = "CTR-TEST"
    state["vendor_name"] = "Test Vendor Ltd"
    return state
