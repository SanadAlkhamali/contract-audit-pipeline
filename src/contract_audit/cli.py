"""Command-line interface.

    python -m contract_audit.cli run     --contract data/contracts/risky_vendor_contract.pdf
    python -m contract_audit.cli resume  --thread <id> --decision approve --reviewer sanad
    python -m contract_audit.cli status  --thread <id>
    python -m contract_audit.cli ledger  [--verify]
    python -m contract_audit.cli seed

``run`` and ``resume`` are separate commands on purpose: the run that pauses for
approval and the run that resumes it are different processes. That is the point
of the checkpointer, and it is how the persistence claim is demonstrated rather
than asserted.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any

from langgraph.types import Command

from contract_audit.config import get_settings
from contract_audit.graph import compile_graph
from contract_audit.observability.logging import bind_run, get_logger
from contract_audit.observability.tracing import configure_tracing
from contract_audit.state import new_state
from contract_audit.tools.ledger import AuditLedger

log = get_logger("contract_audit.cli")


def _config(thread_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": 60}


def _print_interrupt(payload: dict[str, Any], thread_id: str) -> None:
    print("\n" + "=" * 78)
    print("  GRAPH PAUSED - HUMAN APPROVAL REQUIRED")
    print("=" * 78)
    print(f"  thread id     : {thread_id}")
    print(f"  contract      : {payload.get('contract_id')}  ({payload.get('vendor_name')})")
    print(f"  overall risk  : {payload.get('overall_risk')}")
    print(f"  revisions     : {payload.get('revisions')}")
    print(f"  cost so far   : ${payload.get('cost_usd')}")
    print(f"\n  {payload.get('summary', '')[:600]}\n")
    print("  findings:")
    for finding in payload.get("findings", []):
        print(
            f"    [{finding['risk_level']:8s}] clause {finding['clause_id']:>4s}  "
            f"{finding['issue'][:70]}"
        )
        print(f"               cites: {', '.join(finding['policy_citations']) or 'none'}")
    print("\n  The run is checkpointed. This process can exit; resume with:")
    print(
        f"    python -m contract_audit.cli resume --thread {thread_id} "
        f"--decision approve --reviewer <name>"
    )
    print("=" * 78 + "\n")


def _summarise_final(state: dict[str, Any]) -> None:
    report = state.get("risk_report")
    print("\n" + "-" * 78)
    print(f"  status        : {state.get('status')}")
    if report is not None:
        print(f"  contract      : {report.contract_id} ({report.vendor_name})")
        print(f"  overall risk  : {report.overall_risk.value}")
        print(f"  findings      : {len(report.findings)}")
    print(f"  revisions     : {state.get('revision_count', 0)}")
    print(f"  llm calls     : {state.get('llm_calls', 0)}")
    print(f"  cost          : ${float(state.get('cost_usd', 0.0)):.6f}")
    print(f"  fallback used : {state.get('fallback_used', False)}")
    print(f"  guardrails    : {len(state.get('guardrail_events', []))} event(s)")
    for event in state.get("guardrail_events", []):
        print(f"      {event.guardrail:20s} {event.action.value:6s} {event.detail[:70]}")
    if state.get("ledger_entry_id"):
        print(f"  ledger entry  : {state['ledger_entry_id']}")
        print(f"  report archive: {state.get('report_uri', '')}")
    if state.get("errors"):
        print(f"  errors        : {state['errors']}")
    print("-" * 78 + "\n")


def cmd_run(args: argparse.Namespace) -> int:
    settings = get_settings()
    settings.ensure_dirs()
    configure_tracing()

    contract = args.contract
    if Path(contract).exists():
        contract_uri = str(Path(contract).resolve())
    else:
        contract_uri = contract

    thread_id = args.thread or f"audit-{uuid.uuid4().hex[:10]}"
    bind_run(thread_id, contract_uri)

    state = new_state(
        thread_id=thread_id,
        contract_uri=contract_uri,
        requester=args.requester,
        user_request=args.request,
    )

    app = compile_graph()
    result = app.invoke(state, _config(thread_id))

    if "__interrupt__" in result:
        payload = result["__interrupt__"][0].value
        _print_interrupt(payload, thread_id)
        if args.json:
            print(json.dumps(payload, indent=2, default=str))
        return 0

    _summarise_final(result)
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    get_settings().ensure_dirs()
    bind_run(args.thread)

    app = compile_graph()
    snapshot = app.get_state(_config(args.thread))
    if not snapshot.values:
        print(f"ERROR: no checkpoint found for thread {args.thread!r}")
        return 1

    print(f"resuming thread {args.thread} from checkpoint (next: {snapshot.next})")
    result = app.invoke(
        Command(
            resume={
                "decision": args.decision,
                "reviewer": args.reviewer,
                "note": args.note,
            }
        ),
        _config(args.thread),
    )
    _summarise_final(result)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    app = compile_graph()
    snapshot = app.get_state(_config(args.thread))
    if not snapshot.values:
        print(f"no checkpoint for thread {args.thread!r}")
        return 1

    values = snapshot.values
    print(f"thread        : {args.thread}")
    print(f"next node(s)  : {snapshot.next or '(complete)'}")
    print(f"status        : {values.get('status')}")
    print(f"contract      : {values.get('contract_id')} @ {values.get('contract_uri')}")
    print(f"clauses       : {len(values.get('clauses', []))}")
    print(f"revisions     : {values.get('revision_count', 0)}")
    print(f"cost          : ${float(values.get('cost_usd', 0.0)):.6f}")
    print(f"checkpointed  : {snapshot.created_at}")
    return 0


def cmd_ledger(args: argparse.Namespace) -> int:
    ledger = AuditLedger()
    rows = ledger.all_entries()
    print(f"{len(rows)} ledger entr{'y' if len(rows) == 1 else 'ies'}\n")
    for row in rows:
        print(
            f"  seq={row['seq']:<4} {row['entry_id']}  {row['contract_id']:<16} "
            f"{row['overall_risk']:<8} {row['decision']:<8} by {row['reviewer']:<22} "
            f"hash={row['entry_hash'][:12]}"
        )
    if args.verify:
        intact, detail = ledger.verify_chain()
        print(f"\nchain integrity: {'INTACT' if intact else 'BROKEN'} - {detail}")
        return 0 if intact else 2
    return 0


def cmd_seed(_: argparse.Namespace) -> int:
    from scripts.seed_policies import main as seed_main  # type: ignore

    return seed_main()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="contract-audit",
        description="Automated contract audit and vendor compliance pipeline.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="audit a contract")
    run.add_argument("--contract", required=True, help="path, s3:// uri, or bucket key")
    run.add_argument("--thread", default="", help="reuse a specific thread id")
    run.add_argument("--requester", default="operations")
    run.add_argument(
        "--request",
        default="Audit this vendor contract for compliance risk.",
        help="the operator request (scanned by the input guardrail)",
    )
    run.add_argument("--json", action="store_true", help="also print the raw interrupt payload")
    run.set_defaults(func=cmd_run)

    resume = sub.add_parser("resume", help="resume a paused run with a human decision")
    resume.add_argument("--thread", required=True)
    resume.add_argument("--decision", choices=["approve", "reject"], required=True)
    resume.add_argument("--reviewer", default="compliance-officer")
    resume.add_argument("--note", default="")
    resume.set_defaults(func=cmd_resume)

    status = sub.add_parser("status", help="inspect a checkpointed run")
    status.add_argument("--thread", required=True)
    status.set_defaults(func=cmd_status)

    ledger = sub.add_parser("ledger", help="list audit ledger entries")
    ledger.add_argument("--verify", action="store_true", help="verify the hash chain")
    ledger.set_defaults(func=cmd_ledger)

    seed = sub.add_parser("seed", help="seed policies and upload sample contracts")
    seed.set_defaults(func=cmd_seed)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
