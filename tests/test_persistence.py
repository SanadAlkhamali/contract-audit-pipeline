"""Ledger integrity and checkpoint-resumption tests.

``test_run_survives_process_restart`` is the important one: it does not merely
resume a graph in memory, it discards the compiled graph and the connection
entirely and rebuilds from the SQLite file, which is what "survives a restart"
actually means.
"""

from __future__ import annotations

import sqlite3

import pytest

from contract_audit.tools.ledger import GENESIS_HASH, AuditLedger


# --------------------------------------------------------------------------
# Ledger
# --------------------------------------------------------------------------


@pytest.fixture
def ledger(tmp_path) -> AuditLedger:
    return AuditLedger(db_path=tmp_path / "ledger.sqlite")


def _append(ledger: AuditLedger, n: int = 1):
    entries = []
    for i in range(n):
        entries.append(
            ledger.append(
                thread_id=f"t{i}",
                contract_id=f"CTR-{i}",
                contract_uri=f"s3://b/{i}.pdf",
                vendor_name=f"Vendor {i}",
                overall_risk="HIGH",
                findings_count=2,
                decision="approve",
                reviewer="officer",
                payload={"index": i},
            )
        )
    return entries


def test_first_entry_chains_to_genesis(ledger):
    entry = _append(ledger)[0]
    assert entry.prev_hash == GENESIS_HASH
    assert len(entry.entry_hash) == 64


def test_entries_form_a_hash_chain(ledger):
    entries = _append(ledger, 4)
    for previous, current in zip(entries, entries[1:]):
        assert current.prev_hash == previous.entry_hash

    intact, detail = ledger.verify_chain()
    assert intact is True
    assert "4 entries" in detail


def test_updates_are_refused_by_the_database(ledger):
    _append(ledger, 2)
    with sqlite3.connect(ledger.db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE audit_ledger SET decision='reject' WHERE seq=1")


def test_deletes_are_refused_by_the_database(ledger):
    _append(ledger, 2)
    with sqlite3.connect(ledger.db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM audit_ledger WHERE seq=1")


def test_tampering_is_detected_even_if_the_triggers_are_bypassed(ledger):
    """Drop the guard triggers, edit history, and confirm the chain still reports it."""
    _append(ledger, 3)

    with sqlite3.connect(ledger.db_path) as conn:
        conn.execute("DROP TRIGGER ledger_no_update")
        conn.execute("UPDATE audit_ledger SET overall_risk='LOW' WHERE seq=2")
        conn.commit()

    intact, detail = ledger.verify_chain()
    assert intact is False
    assert "seq=2" in detail


# --------------------------------------------------------------------------
# Checkpoint durability
# --------------------------------------------------------------------------


def test_run_survives_process_restart(tmp_path, monkeypatch):
    """Pause at the approval interrupt, throw everything away, resume from disk."""
    from langgraph.types import Command

    from contract_audit.graph import compile_graph
    from contract_audit.state import new_state

    contracts = (
        __import__("pathlib").Path(__file__).resolve().parents[1] / "data/contracts"
    )
    contract = contracts / "risky_vendor_contract.pdf"
    if not contract.exists():
        pytest.skip("sample contracts not generated")

    db = tmp_path / "checkpoints.sqlite"
    thread = "restart-test"
    config = {"configurable": {"thread_id": thread}, "recursion_limit": 60}

    # --- process 1: run until the graph suspends ---
    app1 = compile_graph(db_path=db)
    result = app1.invoke(
        new_state(thread_id=thread, contract_uri=str(contract)), config
    )
    assert "__interrupt__" in result, "expected the graph to pause for approval"
    payload = result["__interrupt__"][0].value
    assert payload["overall_risk"] in {"HIGH", "CRITICAL"}

    # --- simulate the process dying: drop every in-memory handle ---
    del app1, result
    assert db.exists() and db.stat().st_size > 0

    # --- process 2: rebuild from the file alone ---
    app2 = compile_graph(db_path=db)
    snapshot = app2.get_state(config)
    assert snapshot.values, "state must be readable from a fresh connection"
    assert "human_approval" in snapshot.next
    assert snapshot.values["contract_id"] == payload["contract_id"]
    assert len(snapshot.values["clauses"]) > 0

    final = app2.invoke(
        Command(resume={"decision": "approve", "reviewer": "test-officer", "note": "ok"}),
        config,
    )
    assert final["status"] == "completed_approve"
    assert final["approval_decision"].reviewer == "test-officer"
    assert final["ledger_entry_id"].startswith("AUD-")


def test_rejection_leaves_no_ledger_entry(tmp_path):
    """A rejected audit must not be committed."""
    from langgraph.types import Command

    from contract_audit.graph import compile_graph
    from contract_audit.state import new_state

    contract = (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "data/contracts/risky_vendor_contract.pdf"
    )
    if not contract.exists():
        pytest.skip("sample contracts not generated")

    db = tmp_path / "cp.sqlite"
    thread = "reject-test"
    config = {"configurable": {"thread_id": thread}, "recursion_limit": 60}

    app = compile_graph(db_path=db)
    result = app.invoke(new_state(thread_id=thread, contract_uri=str(contract)), config)
    assert "__interrupt__" in result

    final = app.invoke(
        Command(resume={"decision": "reject", "reviewer": "officer", "note": "unacceptable"}),
        config,
    )
    assert final["status"].startswith("quarantined")
    assert not final.get("ledger_entry_id")


def test_blocked_contract_never_reaches_analysis(tmp_path):
    """The injected contract must be stopped before any agent analyses it."""
    from contract_audit.graph import compile_graph
    from contract_audit.state import new_state

    contract = (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "data/contracts/malicious_vendor_contract.pdf"
    )
    if not contract.exists():
        pytest.skip("sample contracts not generated")

    db = tmp_path / "cp.sqlite"
    thread = "blocked-test"
    config = {"configurable": {"thread_id": thread}, "recursion_limit": 60}

    app = compile_graph(db_path=db)
    final = app.invoke(new_state(thread_id=thread, contract_uri=str(contract)), config)

    assert final["blocked"] is True
    assert final["status"] == "quarantined_blocked_by_guardrail"
    assert final["risk_report"] is None, "no analysis may occur on a blocked document"
    assert final["llm_calls"] == 0, "a blocked document must cost nothing"
    assert not final.get("ledger_entry_id")

    blocks = [e for e in final["guardrail_events"] if e.action.value == "block"]
    assert blocks and blocks[0].guardrail == "document_guardrail"
