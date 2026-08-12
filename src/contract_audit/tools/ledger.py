"""Immutable compliance audit trail.

Append-only SQLite ledger where each row carries the SHA-256 of its own payload
plus the hash of the row before it. Editing or deleting any historical row
breaks the chain, and ``verify_chain()`` will report exactly where.

This is what makes the audit trail *immutable* in a way that survives inspection
rather than merely being labelled immutable.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contract_audit.config import get_settings
from contract_audit.observability.logging import get_logger

log = get_logger("contract_audit.tools.ledger")

GENESIS_HASH = "0" * 64

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_ledger (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id        TEXT    NOT NULL UNIQUE,
    thread_id       TEXT    NOT NULL,
    contract_id     TEXT    NOT NULL,
    contract_uri    TEXT    NOT NULL,
    vendor_name     TEXT    NOT NULL,
    overall_risk    TEXT    NOT NULL,
    findings_count  INTEGER NOT NULL,
    decision        TEXT    NOT NULL,
    reviewer        TEXT    NOT NULL,
    note            TEXT    NOT NULL DEFAULT '',
    payload_json    TEXT    NOT NULL,
    latency_ms      REAL    NOT NULL DEFAULT 0,
    cost_usd        REAL    NOT NULL DEFAULT 0,
    llm_calls       INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL,
    prev_hash       TEXT    NOT NULL,
    entry_hash      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_thread ON audit_ledger(thread_id);
CREATE INDEX IF NOT EXISTS idx_ledger_contract ON audit_ledger(contract_id);
"""

# Deleting or updating a committed row is refused at the database level.
_GUARD_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS ledger_no_update
BEFORE UPDATE ON audit_ledger
BEGIN
    SELECT RAISE(ABORT, 'audit_ledger is append-only: updates are forbidden');
END;
CREATE TRIGGER IF NOT EXISTS ledger_no_delete
BEFORE DELETE ON audit_ledger
BEGIN
    SELECT RAISE(ABORT, 'audit_ledger is append-only: deletes are forbidden');
END;
"""


@dataclass
class LedgerEntry:
    seq: int
    entry_id: str
    thread_id: str
    contract_id: str
    vendor_name: str
    overall_risk: str
    decision: str
    reviewer: str
    created_at: str
    prev_hash: str
    entry_hash: str
    cost_usd: float = 0.0
    latency_ms: float = 0.0


def _digest(payload: dict[str, Any], prev_hash: str) -> str:
    """SHA-256 over the canonical payload plus the previous row's hash."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{prev_hash}{canonical}".encode("utf-8")).hexdigest()


class AuditLedger:
    """Append-only, tamper-evident audit trail."""

    def __init__(self, db_path: Path | None = None) -> None:
        settings = get_settings()
        settings.ensure_dirs()
        self.db_path = db_path or settings.ledger_db
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            conn.executescript(_GUARD_TRIGGERS)

    # -- writes --------------------------------------------------------------

    def append(
        self,
        *,
        thread_id: str,
        contract_id: str,
        contract_uri: str,
        vendor_name: str,
        overall_risk: str,
        findings_count: int,
        decision: str,
        reviewer: str,
        note: str = "",
        payload: dict[str, Any] | None = None,
        latency_ms: float = 0.0,
        cost_usd: float = 0.0,
        llm_calls: int = 0,
    ) -> LedgerEntry:
        """Append one audit record, chaining it to the previous row."""
        entry_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
        created_at = datetime.now(timezone.utc).isoformat()
        payload = payload or {}

        record = {
            "entry_id": entry_id,
            "thread_id": thread_id,
            "contract_id": contract_id,
            "contract_uri": contract_uri,
            "vendor_name": vendor_name,
            "overall_risk": overall_risk,
            "findings_count": findings_count,
            "decision": decision,
            "reviewer": reviewer,
            "note": note,
            "payload": payload,
            "created_at": created_at,
        }

        with self._connect() as conn:
            row = conn.execute(
                "SELECT entry_hash FROM audit_ledger ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            prev_hash = row["entry_hash"] if row else GENESIS_HASH
            entry_hash = _digest(record, prev_hash)

            cursor = conn.execute(
                """
                INSERT INTO audit_ledger (
                    entry_id, thread_id, contract_id, contract_uri, vendor_name,
                    overall_risk, findings_count, decision, reviewer, note,
                    payload_json, latency_ms, cost_usd, llm_calls,
                    created_at, prev_hash, entry_hash
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    entry_id, thread_id, contract_id, contract_uri, vendor_name,
                    overall_risk, findings_count, decision, reviewer, note,
                    json.dumps(payload, default=str), latency_ms, cost_usd, llm_calls,
                    created_at, prev_hash, entry_hash,
                ),
            )
            seq = int(cursor.lastrowid or 0)

        log.info(
            "ledger_append",
            entry_id=entry_id,
            seq=seq,
            contract_id=contract_id,
            decision=decision,
            overall_risk=overall_risk,
            entry_hash=entry_hash[:16],
            prev_hash=prev_hash[:16],
        )
        return LedgerEntry(
            seq=seq, entry_id=entry_id, thread_id=thread_id, contract_id=contract_id,
            vendor_name=vendor_name, overall_risk=overall_risk, decision=decision,
            reviewer=reviewer, created_at=created_at, prev_hash=prev_hash,
            entry_hash=entry_hash, cost_usd=cost_usd, latency_ms=latency_ms,
        )

    # -- reads ---------------------------------------------------------------

    def all_entries(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM audit_ledger ORDER BY seq").fetchall()

    def by_thread(self, thread_id: str) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM audit_ledger WHERE thread_id = ? ORDER BY seq", (thread_id,)
            ).fetchall()

    def count(self) -> int:
        with self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) AS n FROM audit_ledger").fetchone()["n"])

    # -- integrity -----------------------------------------------------------

    def verify_chain(self) -> tuple[bool, str]:
        """Recompute every hash. Returns (intact, human-readable detail)."""
        rows = self.all_entries()
        prev_hash = GENESIS_HASH

        for row in rows:
            record = {
                "entry_id": row["entry_id"],
                "thread_id": row["thread_id"],
                "contract_id": row["contract_id"],
                "contract_uri": row["contract_uri"],
                "vendor_name": row["vendor_name"],
                "overall_risk": row["overall_risk"],
                "findings_count": row["findings_count"],
                "decision": row["decision"],
                "reviewer": row["reviewer"],
                "note": row["note"],
                "payload": json.loads(row["payload_json"]),
                "created_at": row["created_at"],
            }
            expected = _digest(record, prev_hash)
            if row["prev_hash"] != prev_hash:
                return False, f"broken link at seq={row['seq']} ({row['entry_id']}): prev_hash mismatch"
            if row["entry_hash"] != expected:
                return False, f"tampered payload at seq={row['seq']} ({row['entry_id']}): hash mismatch"
            prev_hash = row["entry_hash"]

        detail = f"chain intact across {len(rows)} entr{'y' if len(rows) == 1 else 'ies'}"
        log.info("ledger_verify", intact=True, entries=len(rows))
        return True, detail
