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
def isolated_offline_environment(tmp_path, monkeypatch):
    """Isolate every test from real state and from the network.

    Two things at once, because they must be applied before the settings cache
    is rebuilt:

    * ``GROQ_API_KEY`` is cleared so the pipeline runs on its deterministic tier
      and no test needs a key or a network.
    * ``DATA_DIR`` is redirected to a temp directory so graph-level tests, which
      run the real pipeline end to end, cannot append their fixtures to the
      audit ledger that ships with the project - the one artefact whose entire
      purpose is to be trustworthy.

    ``POLICIES_DIR`` still points at the real corpus: it is read-only reference
    data the tests legitimately need, and redirecting it would leave the graph
    with nothing to retrieve.
    """
    import contract_audit.config as config

    monkeypatch.setenv("GROQ_API_KEY", "")
    monkeypatch.setenv("POLICIES_DIR", str(ROOT / "data" / "policies"))
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)

    get_settings.cache_clear()  # type: ignore[attr-defined]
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
