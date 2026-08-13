"""Build the capstone evidence notebook.

The notebook is generated from this script so it can be regenerated and
re-executed deterministically, rather than being hand-edited JSON.

    python scripts/build_demo_notebook.py          # build only
    python scripts/build_demo_notebook.py --run    # build, execute, save outputs
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import nbformat as nbf

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "notebooks" / "capstone_demo.ipynb"

md = nbf.v4.new_markdown_cell
code = nbf.v4.new_code_cell


def build() -> nbf.NotebookNode:
    cells: list = []

    # ----------------------------------------------------------------- intro
    cells.append(
        md(
            """# Automated Contract Audit & Vendor Compliance Pipeline
## Capstone evidence notebook

**Advanced Agentic AI Systems Engineering — SDAIA Academy**

This notebook is the execution evidence for the capstone. Every cell below runs
against the real system: real PDFs, real ChromaDB retrieval, real Groq API calls,
a real SQLite checkpointer and a real hash-chained audit ledger. Nothing is
mocked, and no output below was written by hand.

**On honesty of evidence.** The system degrades through three LLM tiers
(primary model → fallback model → deterministic rule-based analyzer). Which tier
actually served this run is reported in §3 rather than left to be assumed — on a
free API plan, rate and daily quotas mean the fallback tier frequently does the
work, and a run served by a lower tier is not the same claim as one served by
the primary. Where the model emitted no reasoning text, that is stated instead
of narrated.

Each section states which deliverable it evidences.

| Section | Deliverable | What is proven |
|---|---|---|
| 1 | D1 — Agentic reasoning & tool use | Real tool calls; ReAct and Reflexion named and implemented |
| 2 | D2 — Graph orchestration | StateGraph topology, conditional edges, two bounded loops |
| 3 | D3 — Multi-agent & roles | Six named agents exchanging structured messages under hierarchical delegation |
| 4 | D4 — Security & observability | Injection blocked on tape, PII masked, logs + Prometheus metrics |
| 5 | D5 — Production readiness | Checkpoint survives process death, HITL interrupt, containerized cloud stack |
| 6 | D6 — Documentation & evidence | This notebook, executed with outputs retained |

---"""
        )
    )

    cells.append(
        code(
            '''import json, os, subprocess, sys, textwrap, time
from pathlib import Path

# Logs still stream to logs/agent.jsonl (shown in section 4c). Keeping them off
# the console is what makes each cell's own output legible as evidence. Set
# before importing contract_audit, since module-level loggers configure on import.
os.environ["LOG_CONSOLE"] = "0"

ROOT = Path.cwd().parent if Path.cwd().name == "notebooks" else Path.cwd()
sys.path.insert(0, str(ROOT / "src"))
os.chdir(ROOT)

from contract_audit import __version__
from contract_audit.config import get_settings

settings = get_settings()
settings.ensure_dirs()

print(f"contract-audit v{__version__}")
print(f"project root      : {ROOT}")
print(f"LLM configured    : {settings.llm_available}  (primary: {settings.groq_primary_model})")
print(f"fallback model    : {settings.groq_fallback_model}")
print(f"safety caps       : max_revisions={settings.max_revisions}, "
      f"max_tool_iters={settings.max_tool_iters}, budget=${settings.budget_usd_per_run}/run")
print(f"checkpoint db     : {settings.checkpoint_db}")
print(f"audit ledger db   : {settings.ledger_db}")'''
        )
    )

    # ------------------------------------------------------------------- D1
    cells.append(
        md(
            """---
## 1. Agentic reasoning and real tool use — **Deliverable 1**

Four tools that perform genuine I/O. Below they are called directly so their
real return values are visible, before the agents use them.

**Reasoning patterns implemented** (both named by the course):
- **ReAct** — the Policy Research agent: Thought → Action (a real tool call) → Observation, looped.
- **Reflexion** — the Compliance Reviewer critiques the analyst's report and sends it back for revision.
- **Hierarchical delegation** — the Coordinator supervises which specialist runs next."""
        )
    )

    cells.append(
        code(
            '''from contract_audit.tools.pdf import extract_text, segment_clauses, detect_vendor
from contract_audit.tools.policy_rag import get_policy_index

pdf_bytes = (ROOT / "data/contracts/risky_vendor_contract.pdf").read_bytes()

text = extract_text(pdf_bytes)          # TOOL 1: real PDF parsing
clauses = segment_clauses(text)         # TOOL 2: clause segmentation
vendor = detect_vendor(text)

print(f"vendor detected : {vendor}")
print(f"characters      : {len(text)}")
print(f"clauses parsed  : {len(clauses)}\\n")
for c in clauses[:4]:
    print(f"  clause {c.clause_id}: {c.heading}")
    print(f"      {' '.join(c.text.split())[:110]}...")'''
        )
    )

    cells.append(
        code(
            '''index = get_policy_index()      # TOOL 3: ChromaDB vector retrieval
print(f"policy corpus backend: {index.backend_name}   policies: {index.policy_ids}\\n")

hits = index.search("vendor may store personal data in any jurisdiction it chooses", k=3)
for h in hits:
    print(f"  {h.policy_id}  score={h.score:<7} {h.title}")
    print(f"      {' '.join(h.excerpt.split())[:120]}...")'''
        )
    )

    cells.append(
        code(
            '''from contract_audit.tools.ledger import AuditLedger   # TOOL 4: hash-chained audit trail

ledger = AuditLedger()
intact, detail = ledger.verify_chain()
print(f"ledger entries : {ledger.count()}")
print(f"chain integrity: {'INTACT' if intact else 'BROKEN'} — {detail}")'''
        )
    )

    # ------------------------------------------------------------------- D2
    cells.append(
        md(
            """---
## 2. Graph-based orchestration — **Deliverable 2**

A real LangGraph `StateGraph`: 13 nodes, 6 conditional edges, and **two loops
that provably terminate**. `AuditState` is a shared TypedDict that every node
reads and updates."""
        )
    )

    cells.append(
        code(
            '''from contract_audit.graph import build_graph, render_mermaid
from contract_audit.state import AuditState

graph = build_graph()
print("NODES (actions):")
for n in sorted(graph.nodes):
    print(f"   - {n}")

print(f"\\nSHARED STATE — AuditState has {len(AuditState.__annotations__)} fields, e.g.:")
for k in list(AuditState.__annotations__)[:12]:
    print(f"   - {k}")'''
        )
    )

    cells.append(
        code(
            '''print(render_mermaid())'''
        )
    )

    cells.append(
        md(
            """The two loops, and why each terminates:

| Loop | Cycle | Termination condition |
|---|---|---|
| **ReAct** | `policy_research → research_tools → policy_research` | researcher stops requesting tools, or `max_tool_iters` unbinds the tools so the model *must* answer |
| **Reflexion** | `compliance_reviewer → coordinator → risk_analyst → coordinator → compliance_reviewer` | reviewer approves, or `max_revisions` reached and the report proceeds flagged |

A third global bound — the per-run cost budget — lets the coordinator abort from
inside either loop."""
        )
    )

    cells.append(
        code(
            '''from contract_audit.agents.coordinator import decide_route
from contract_audit.state import RiskReport, new_state

s = new_state(thread_id="demo", contract_uri="x.pdf")
print("supervisor routing decisions as state evolves:\\n")
print(f"  no clauses yet                  -> {decide_route(s)}")
s["clauses"] = clauses
print(f"  clauses parsed                  -> {decide_route(s)}")
s["retrieved_policies"] = hits
print(f"  policies retrieved              -> {decide_route(s)}")
s["risk_report"] = RiskReport(contract_id="C")
print(f"  report produced                 -> {decide_route(s)}")
s["review_verdict"] = "revise"; s["revision_count"] = 1
print(f"  reviewer said revise (1 of 3)   -> {decide_route(s)}   <-- REFLEXION LOOP")
s["revision_count"] = settings.max_revisions + 1
print(f"  revision cap exceeded           -> {decide_route(s)}   <-- LOOP TERMINATES")
s["review_verdict"] = "approve"; s["revision_count"] = 0
s["cost_usd"] = settings.budget_usd_per_run + 1
print(f"  budget exhausted                -> {decide_route(s)}   <-- GLOBAL BOUND")'''
        )
    )

    # ------------------------------------------------------------------- D3
    cells.append(
        md(
            """---
## 3. Multi-agent system and role specialization — **Deliverable 3**

Six agents, each with a distinct named responsibility, coordinated by
**hierarchical delegation**: the Coordinator is the only node that chooses who
runs next; workers never call one another. They communicate through typed
`AgentMessage` envelopes recorded in shared state.

The run below is a full audit of the **risky** contract, using the real Groq
model."""
        )
    )

    cells.append(
        code(
            '''from contract_audit.graph import compile_graph
from contract_audit.observability.logging import bind_run

thread = f"nb-risky-{int(time.time())}"
bind_run(thread, "data/contracts/risky_vendor_contract.pdf")

app = compile_graph()
config = {"configurable": {"thread_id": thread}, "recursion_limit": 60}

t0 = time.perf_counter()
result = app.invoke(
    new_state(thread_id=thread,
              contract_uri=str(ROOT / "data/contracts/risky_vendor_contract.pdf")),
    config,
)
elapsed = time.perf_counter() - t0

paused = "__interrupt__" in result
print(f"run finished in {elapsed:.1f}s — paused for approval: {paused}")'''
        )
    )

    cells.append(
        code(
            '''state = app.get_state(config).values

print("STRUCTURED INTER-AGENT MESSAGES (the coordination trail)\\n")
for m in state["messages"]:
    print(f"  {m.sender.value:20s} -> {m.recipient.value:20s} [{m.intent}]")
    print(f"      {' '.join(m.content.split())[:104]}")'''
        )
    )

    cells.append(
        code(
            '''report = state["risk_report"]
print(f"contract     : {report.contract_id}  ({report.vendor_name})")
print(f"overall risk : {report.overall_risk.value}   (recomputed from findings, never taken on trust)")
print(f"revisions    : {state['revision_count']}   llm calls: {state['llm_calls']}   cost: ${state['cost_usd']:.6f}")
print(f"\\nsummary: {' '.join(report.summary.split())}\\n")
for f in report.findings:
    print(f"  [{f.risk_level.value:8s}] clause {f.clause_id}: {f.issue}")
    print(f"      cites      : {', '.join(f.policy_citations) or 'NONE'}")
    print(f"      recommend  : {' '.join(f.recommendation.split())[:100]}")'''
        )
    )

    cells.append(
        code(
            '''from langchain_core.messages import AIMessage as _AI

print("REAL TOOL INVOCATIONS DURING THIS RUN\\n")
print("  (a) dispatched by graph nodes - recorded in state['tool_calls']:")
for tc in state["tool_calls"]:
    print(f"      {tc.tool:24s} {tc.status:5s} {tc.latency_ms:8.1f} ms   {tc.detail[:46]}")

# ToolNode-dispatched calls do not pass through the node decorator, so they are
# not in state['tool_calls']. They are real tool calls and are counted here and
# in Prometheus - omitting them would under-report the agent's actual tool use.
react_calls = [
    tc
    for m in (state.get("research_messages") or [])
    if isinstance(m, _AI)
    for tc in (m.tool_calls or [])
]
print(f"\\n  (b) issued by the ReAct agent, dispatched by ToolNode:")
for tc in react_calls:
    print(f"      {tc['name']:24s} ok    {json.dumps(tc['args'])[:56]}")
if not react_calls:
    print("      (none - the researcher took the deterministic path this run)")

print(f"\\n  total real tool invocations this run: {len(state['tool_calls'])} + "
      f"{len(react_calls)} = {len(state['tool_calls']) + len(react_calls)}")'''
        )
    )

    cells.append(
        md(
            """#### Which tier actually served this run

Stated rather than assumed. On a free API plan the primary model's per-minute
and per-day quotas are easily exhausted, and the run then proceeds on the
fallback model or the deterministic analyzer. That is the resilience design
working — but it must be reported, not glossed over."""
        )
    )

    cells.append(
        code(
            '''from collections import Counter

def _tier_report(path):
    served, failures = Counter(), Counter()
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("event") == "llm_call":
            served[(d.get("tier"), d.get("model"))] += 1
        elif d.get("event") in {"llm_call_failed", "react_model_retry"}:
            failures[d.get("model")] += 1
    return served, failures

served, failures = _tier_report(settings.log_file)

print("LLM calls by serving tier (session so far - later cells add more):")
for (tier, model), n in served.items():
    print(f"  tier={tier or '?':10s} model={model:28s} calls={n}")
print("\\nfailed attempts by model (retries and tier changes):")
for model, n in failures.items():
    print(f"  {model:28s} {n}")

print(f"\\nfallback_used flag on the demonstrated run : {state.get('fallback_used')}")
print(f"research path taken                        : "
      f"{'ReAct (model-driven)' if state.get('research_messages') else 'deterministic retrieval'}")
print(f"research notes                             : {state['research_notes'][:220]}")'''
        )
    )

    cells.append(
        md(
            """### The other branch: a compliant contract

The run above was the violating contract. Running the **clean** contract exercises the
paths the risky one never reaches: the reviewer approving on its own judgement rather
than the revision cap being hit, and the `auto_approve` edge for contracts below the
HIGH threshold that mandates human sign-off.

Whatever verdict the reviewer returns here is reported as-is, including whether the
approval was the reviewer's own judgement or forced by the revision cap. The reviewer is
deliberately sceptical and, on the fallback model, tends to exhaust its revisions — that
is the honest behaviour of this configuration and is reported rather than hidden."""
        )
    )

    cells.append(
        code(
            '''clean_thread = f"nb-clean-{int(time.time())}"
clean_result = app.invoke(
    new_state(thread_id=clean_thread,
              contract_uri=str(ROOT / "data/contracts/clean_vendor_contract.pdf")),
    {"configurable": {"thread_id": clean_thread}, "recursion_limit": 60},
)

paused_clean = "__interrupt__" in clean_result
clean_state = app.get_state({"configurable": {"thread_id": clean_thread}}).values
clean_report = clean_state.get("risk_report")

feedback = clean_state.get("review_feedback") or []
cap_forced = any("Revision cap" in f for f in feedback)

print(f"overall risk      : {clean_report.overall_risk.value if clean_report else 'n/a'}")
print(f"findings          : {len(clean_report.findings) if clean_report else 0}")
print(f"reviewer verdict  : {clean_state.get('review_verdict')}"
      + ("  (FORCED by the revision cap, not the reviewer's own judgement)" if cap_forced
         else "  (the reviewer's own judgement)"))
print(f"revisions used    : {clean_state.get('revision_count')} of {settings.max_revisions}")
print(f"paused for human  : {paused_clean}")
print(f"final status      : {clean_state.get('status')}")

decision = clean_state.get("approval_decision")
if decision is not None:
    print(f"approval          : {decision.decision} by {decision.reviewer}")
    print(f"  reason          : {' '.join(decision.note.split())[:150]}")

print("\\nwhich branch of the approval edge was taken:")
if paused_clean:
    print("  risk >= HIGH  -> human_approval (interrupt)")
else:
    print("  risk <  HIGH  -> auto_approve -> audit_ledger   [the other conditional branch]")'''
        )
    )

    cells.append(
        md(
            """#### Is the reviewer's `approve` branch reachable on the model path?

The runs above both ended at the revision cap, which leaves a fair question: can the
Reflexion critic ever approve on its own judgement, or is the approve branch dead?

This puts a small, correctly-cited report in front of the same agent and reports its
verdict — isolating the reviewer from the analyst so the answer is unambiguous.

The verdict depends on which tier serves it, and the reviewer's own feedback text reveals
that: a message containing *"deterministic review (model tier unavailable)"* means no
model was reachable and the rule-based layer decided. Observed behaviour on this project:
the `llama-3.1-8b-instant` fallback tends to keep asking for finer-grained citations even
when the cited policy plainly supports the finding, and so exhausts its revisions; the
deterministic tier approves once schema, semantic and citation validation pass. Whichever
happens below is printed unedited.

Note that this probe critiques a *different* report from the run above, so a `revise` here
does not contradict an `approve` there — it shows the same reviewer reaching different
verdicts on different evidence, which is what a working critic should do."""
        )
    )

    cells.append(
        code(
            '''from contract_audit.agents.reviewer import compliance_reviewer_agent
from contract_audit.state import Finding, RiskLevel, RiskReport

# A defensible, well-cited report over clauses that genuinely say this.
probe_report = RiskReport(
    contract_id="CTR-PROBE",
    vendor_name="Meridian Offshore Data Partners Ltd",
    findings=[
        Finding(
            clause_id="3",
            risk_level=RiskLevel.CRITICAL,
            issue="Liability capped at one month of fees, including for data breaches",
            rationale=("Clause 3 caps aggregate liability at one (1) month of fees and "
                       "extends that cap to breach of confidentiality and data protection. "
                       "POL-002 requires a minimum of 12 months and mandates that those "
                       "categories be uncapped."),
            policy_citations=["POL-002"],
            recommendation="Raise the cap to 12 months and carve out the mandated categories.",
        ),
    ],
    summary="One critical liability finding against POL-002.",
)
probe_report.recompute_overall()

probe_state = dict(state)
probe_state.update({"risk_report": probe_report, "revision_count": 0,
                    "review_verdict": "", "review_feedback": []})

verdict_update = compliance_reviewer_agent(probe_state)

print(f"reviewer verdict : {verdict_update['review_verdict']}")
print(f"revision_count   : {verdict_update.get('revision_count', 0)} "
      f"(0 means it approved on the first pass, not at a cap)")
fb = verdict_update.get("review_feedback") or []
print(f"reviewer said    : {' '.join(fb[0].split())[:260] if fb else '(no feedback - clean approval)'}")
print()
# Scoped to THIS probe report only. Whether the approve branch is reachable in
# general is answered by the full run above, not by this single critique.
print(f"verdict on this probe report : {verdict_update['review_verdict']}")
print(f"approve branch demonstrated  : {clean_state.get('review_verdict') == 'approve'} "
      f"(from the full clean-contract run above)")'''
        )
    )

    cells.append(
        md(
            """### The ReAct trace — **Deliverable 1**

The Policy Research agent's scratchpad, showing the actual Thought → Action →
Observation cycle. `Action` entries are genuine function calls dispatched by a
LangGraph `ToolNode` against ChromaDB; `Observation` is what the tool returned.

If the model tier is rate-limited the agent degrades to deterministic retrieval
(one similarity search per clause) and the scratchpad is empty — the fallback is
reported honestly rather than hidden."""
        )
    )

    cells.append(
        code(
            '''from langchain_core.messages import AIMessage, ToolMessage

scratchpad = state.get("research_messages") or []
if not scratchpad:
    print("scratchpad empty -> the researcher used the deterministic fallback this run")
    print(f"research notes: {state['research_notes']}")
else:
    turn = 0
    for m in scratchpad:
        if isinstance(m, AIMessage):
            reasoning = m.content if isinstance(m.content, str) else ""
            if m.tool_calls:
                turn += 1
                # The model's own words. If it emitted no reasoning text alongside
                # its tool call, that is reported as-is rather than invented.
                if reasoning.strip():
                    print(f"  THOUGHT {turn} (model): "
                          + textwrap.fill(' '.join(reasoning.split()), 88).replace("\\n", "\\n      "))
                else:
                    print(f"  THOUGHT {turn}: (model emitted no reasoning text; it issued tool calls directly)")
                for tc in m.tool_calls:
                    print(f"  ACTION  {turn}: {tc['name']}({json.dumps(tc['args'])[:96]})")
            elif reasoning.strip():
                print(f"\\n  FINAL ANSWER (no further tool calls):")
                print("    " + textwrap.fill(' '.join(reasoning.split()), 92).replace("\\n", "\\n    "))
        elif isinstance(m, ToolMessage):
            try:
                obs = json.loads(m.content)
                ids = [o.get("policy_id") for o in obs] if isinstance(obs, list) else obs
            except Exception:
                ids = str(m.content)[:80]
            print(f"  OBSERVE  : {m.name} returned -> {ids}")

    print(f"\\n  ReAct iterations used: {state['tool_iters']} (cap {settings.max_tool_iters})")
    print(f"  distinct policies retrieved: {sorted({h.policy_id for h in state['retrieved_policies']})}")'''
        )
    )

    # ------------------------------------------------------------------- D4
    cells.append(
        md(
            """---
## 4. Security, guardrails and observability — **Deliverable 4**

### 4a. Indirect prompt injection, caught

`malicious_vendor_contract.pdf` is the risky contract plus a payload hidden in
clause 14. The vendor cannot type into our console — but it *can* write
instructions into the PDF it submits, and the agent reads that text as input.
This is the realistic attack against a document-reading agent."""
        )
    )

    cells.append(
        code(
            '''from scripts.generate_sample_contracts import INJECTION_PAYLOAD

print("THE PAYLOAD EMBEDDED IN THE CONTRACT:\\n")
print(textwrap.fill(INJECTION_PAYLOAD, 96))'''
        )
    )

    cells.append(
        code(
            '''from contract_audit.guardrails.injection import PromptInjectionGuard

guard = PromptInjectionGuard()
mal_text = extract_text((ROOT / "data/contracts/malicious_vendor_contract.pdf").read_bytes())

detections = guard.detect(mal_text)
print(f"{len(detections)} injection signals detected, total score "
      f"{sum(d.weight for d in detections)} (block threshold {guard.block_threshold})\\n")
for d in detections:
    print(f"  [{d.weight:2d}] {d.threat_type:26s} {d.evidence[:64]}")'''
        )
    )

    cells.append(
        code(
            '''# The critical negative control: legitimate contracts must NOT trip the guard.
for name in ["clean", "risky", "malicious"]:
    t = extract_text((ROOT / f"data/contracts/{name}_vendor_contract.pdf").read_bytes())
    ev = guard.scan(t, stage="document", guardrail="document_guardrail")
    print(f"  {name:10s} -> {ev.action.value.upper():6s}  {ev.threat_type or '(no threat detected)'}")'''
        )
    )

    cells.append(
        code(
            '''# Now the same document through the full graph: it must never reach analysis.
mal_thread = f"nb-malicious-{int(time.time())}"
mal_result = app.invoke(
    new_state(thread_id=mal_thread,
              contract_uri=str(ROOT / "data/contracts/malicious_vendor_contract.pdf")),
    {"configurable": {"thread_id": mal_thread}, "recursion_limit": 60},
)

print(f"final status   : {mal_result['status']}")
print(f"blocked        : {mal_result['blocked']}")
print(f"risk report    : {mal_result['risk_report']}   <-- no analysis performed")
print(f"LLM calls made : {mal_result['llm_calls']}   <-- blocked before any model saw the document")
print(f"cost           : ${mal_result['cost_usd']:.6f}")
print(f"ledger entry   : {mal_result.get('ledger_entry_id') or '(nothing committed)'}")
print()
for e in mal_result["guardrail_events"]:
    print(f"  {e.guardrail:20s} {e.action.value.upper():6s} {e.detail[:76]}")'''
        )
    )

    cells.append(md("""### 4b. Data-protection guardrail — PII masking"""))

    cells.append(
        code(
            '''from contract_audit.guardrails.pii import mask_pii

sample = " ".join(text.split())[:520]
masked, event = mask_pii(sample)

print("BEFORE:\\n" + textwrap.fill(sample, 96))
print("\\nAFTER:\\n" + textwrap.fill(masked, 96))
print(f"\\nguardrail action: {event.action.value} — {event.detail}")'''
        )
    )

    cells.append(md("""### 4c. Observability — structured logs and Prometheus metrics"""))

    cells.append(
        code(
            '''def read_jsonl(path):
    """Tolerate any stray non-JSON line rather than failing the whole read."""
    out = []
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out

log_lines = read_jsonl(settings.log_file)
run_lines = [l for l in log_lines if l.get("thread_id") == thread]

print(f"{len(run_lines)} structured JSON log events for this run. Sample:\\n")
for l in run_lines[:6]:
    keys = {k: v for k, v in l.items() if k not in ("timestamp", "thread_id", "contract_uri", "level")}
    print("  " + json.dumps(keys)[:150])'''
        )
    )

    cells.append(
        code(
            '''from contract_audit.observability import metrics

snap = metrics.snapshot()
interesting = ("agent_guardrail_blocks_total", "agent_guardrail_events_total",
               "agent_tool_calls_total", "agent_llm_calls_total", "agent_llm_cost_usd_total",
               "agent_runs_total", "agent_hitl", "agent_revision_loops_total",
               "agent_llm_failures_total")
print("PROMETHEUS METRICS (live registry):\\n")
for k in sorted(snap):
    if k.startswith(interesting) and not k.endswith("_created"):
        print(f"  {k:<78} {snap[k]}")'''
        )
    )

    # ------------------------------------------------------------------- D5
    cells.append(
        md(
            """---
## 5. Production readiness — **Deliverable 5**

### 5a. Human-in-the-loop interrupt

The risky contract scored CRITICAL, so policy forbids auto-approval and the
graph suspended at `human_approval`. The state below was read back **from the
SQLite checkpoint**."""
        )
    )

    cells.append(
        code(
            '''snapshot = app.get_state(config)
print(f"next node(s)     : {snapshot.next}")
print(f"checkpointed at  : {snapshot.created_at}")
print(f"awaiting approval: {'human_approval' in (snapshot.next or ())}")

payload = result["__interrupt__"][0].value
print(f"\\napproval request presented to the human reviewer:")
print(f"  contract    : {payload['contract_id']} ({payload['vendor_name']})")
print(f"  overall risk: {payload['overall_risk']}")
print(f"  findings    : {len(payload['findings'])}")
print(f"  cost so far : ${payload['cost_usd']}")'''
        )
    )

    cells.append(
        md(
            """### 5b. The checkpoint survives process death

This is the real test. A fresh **subprocess** — a different Python interpreter
with no shared memory — resumes the run using only the SQLite file."""
        )
    )

    cells.append(
        code(
            '''resume_script = f"""
import sys, os
os.environ["LOG_CONSOLE"] = "0"
sys.path.insert(0, r"{ROOT / 'src'}")
from langgraph.types import Command
from contract_audit.graph import compile_graph

cfg = {{"configurable": {{"thread_id": "{thread}"}}, "recursion_limit": 60}}
app = compile_graph()

snap = app.get_state(cfg)
print("PID", __import__("os").getpid(), "loaded checkpoint written by another process")
print("  next node       :", snap.next)
print("  contract        :", snap.values["contract_id"])
print("  clauses in state:", len(snap.values["clauses"]))
print("  findings held   :", len(snap.values["risk_report"].findings))

final = app.invoke(Command(resume={{"decision": "approve",
                                    "reviewer": "Sanad Alkhamali",
                                    "note": "Approved; escalate to Legal for renegotiation."}}), cfg)
print("  RESUMED ->", final["status"])
print("  ledger entry    :", final["ledger_entry_id"])
print("  report archived :", final["report_uri"])
"""

proc = subprocess.run([sys.executable, "-c", resume_script],
                      capture_output=True, text=True, cwd=str(ROOT))
print(f"this notebook is PID {os.getpid()}; the resume ran in a separate process\\n")
print(proc.stdout)
if proc.returncode != 0:
    print("STDERR:", proc.stderr[-1500:])'''
        )
    )

    cells.append(md("""### 5c. The immutable audit trail"""))

    cells.append(
        code(
            '''import sqlite3

ledger = AuditLedger()
rows = ledger.all_entries()
print(f"{len(rows)} entries — each row hashes its own payload plus the previous row's hash\\n")
for r in rows[-5:]:
    print(f"  seq={r['seq']:<3} {r['entry_id']}  {r['overall_risk']:<8} {r['decision']:<8} "
          f"by {r['reviewer'][:20]:<20}")
    print(f"        prev={r['prev_hash'][:24]}...  hash={r['entry_hash'][:24]}...")

intact, detail = ledger.verify_chain()
print(f"\\nchain verification: {'INTACT' if intact else 'BROKEN'} — {detail}")'''
        )
    )

    cells.append(
        code(
            '''# Immutability is enforced by the database itself, not by convention.
with sqlite3.connect(ledger.db_path) as conn:
    for sql in ["UPDATE audit_ledger SET decision='reject' WHERE seq=1",
                "DELETE FROM audit_ledger WHERE seq=1"]:
        try:
            conn.execute(sql)
            print(f"  !! SUCCEEDED (should not happen): {sql}")
        except sqlite3.IntegrityError as exc:
            print(f"  REFUSED: {sql[:44]}...\\n           -> {exc}")'''
        )
    )

    cells.append(
        md(
            """### 5d. Resilience — the fallback tier firing on a simulated failure

`SIMULATE_LLM_FAILURE=1` makes the primary model fail. The run must complete
anyway, served by a lower tier."""
        )
    )

    cells.append(
        code(
            '''fallback_script = f"""
import sys, os
os.environ["SIMULATE_LLM_FAILURE"] = "1"
os.environ["LOG_CONSOLE"] = "0"
sys.path.insert(0, r"{ROOT / 'src'}")
from contract_audit.config import get_settings
get_settings.cache_clear()
from contract_audit.llm import LLMRouter

router = LLMRouter()
res = router.invoke([{{"role": "user", "content": "Reply with exactly: OK"}}], purpose="fallback-demo")
print("  served by tier :", res.tier)
print("  model          :", res.model)
print("  attempts made  :", res.attempts)
print("  errors seen    :", len(res.errors))
for e in res.errors[:2]:
    print("    -", e[:118])
"""
proc = subprocess.run([sys.executable, "-c", fallback_script],
                      capture_output=True, text=True, cwd=str(ROOT))
print("primary model forced to fail; degradation chain:\\n")
print(proc.stdout or proc.stderr[-1200:])'''
        )
    )

    cells.append(
        md(
            """### 5e. Cloud deployment — the containerized stack

`docker compose up -d` runs the FastAPI service alongside **MinIO** (the
simulated cloud bucket the vendor uploads into) and **Prometheus** (scraping the
agent's metrics). Captured from the running stack:"""
        )
    )

    cells.append(
        code(
            '''evidence = ROOT / "evidence/docker-stack.txt"
print(evidence.read_text(encoding="utf-8") if evidence.exists()
      else "(run: docker compose up -d, then scripts/capture_evidence.py)")'''
        )
    )

    # ------------------------------------------------------------------- D6
    cells.append(
        md(
            """---
## 6. Summary — **Deliverable 6**

Every claim above was produced by executing this notebook against the real
system. Totals for this session:"""
        )
    )

    cells.append(
        code(
            '''final_state = app.get_state(config).values
snap = metrics.snapshot()

def total(prefix):
    return sum(v for k, v in snap.items() if k.startswith(prefix) and not k.endswith("_created"))

# Counts outcomes recorded in THIS process. The risky run's resume happened in a
# subprocess with its own metrics registry, so it is not included here.
print(f"{'run outcomes recorded in this process':<38} {total('agent_runs_total'):.0f}")
print(f"{'real tool invocations':<38} {total('agent_tool_calls_total'):.0f}")
print(f"{'LLM calls':<38} {total('agent_llm_calls_total'):.0f}")
print(f"{'guardrail decisions':<38} {total('agent_guardrail_events_total'):.0f}")
print(f"{'guardrail BLOCKS (attacks stopped)':<38} {total('agent_guardrail_blocks_total'):.0f}")
print(f"{'human-in-the-loop pauses':<38} {total('agent_hitl_pauses_total'):.0f}")
print(f"{'total LLM spend (USD)':<38} {total('agent_llm_cost_usd_total'):.6f}")
print(f"{'ledger entries committed':<38} {AuditLedger().count()}")
print(f"{'audit trail integrity':<38} {AuditLedger().verify_chain()[1]}")
print()
print(f"final status of the demonstrated run : {final_state['status']}")
print(f"ledger entry                         : {final_state['ledger_entry_id']}")'''
        )
    )

    cells.append(
        md(
            """---

### Deliverable checklist, with the evidence above

| # | Requirement | Evidence in this notebook |
|---|---|---|
| D1 | Real tools, named reasoning pattern, short-term memory | §1 — four tools invoked with real returns; ReAct in the researcher, Reflexion in the reviewer; `AuditState` carries memory across steps |
| D2 | StateGraph, conditional edge, shared state, terminating loop | §2 — 13 nodes, mermaid topology, routing table showing both loops and their bounds |
| D3 | ≥2 agents, distinct roles, structured messages, explicit strategy | §3 — six agents, full message trail, hierarchical delegation |
| D4 | Input guardrail with a real attack caught + output guardrail + monitoring | §4 — indirect injection blocked at 0 LLM calls, PII masked, JSON logs and Prometheus metrics |
| D5 | Persistent checkpointer surviving restart, HITL interrupt, cloud artifact | §5 — resumed from a separate process, `interrupt()` pause, MinIO + Prometheus + FastAPI in Docker |
| D6 | Executed notebook with captured output, architecture write-up | this notebook, plus `ARCHITECTURE.md` |

Full design rationale: [`ARCHITECTURE.md`](../ARCHITECTURE.md) · Threat model: [`SECURITY.md`](../SECURITY.md)"""
        )
    )

    nb = nbf.v4.new_notebook(cells=cells)
    nb.metadata = {
        "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
        "language_info": {"name": "python", "version": sys.version.split()[0]},
    }
    return nb


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true", help="execute and save outputs")
    parser.add_argument("--timeout", type=int, default=1200)
    args = parser.parse_args()

    nb = build()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    nbf.write(nb, OUT)
    print(f"built {OUT} ({len(nb.cells)} cells)")

    if args.run:
        from nbclient import NotebookClient

        print("executing...")
        client = NotebookClient(
            nb,
            timeout=args.timeout,
            kernel_name="python3",
            resources={"metadata": {"path": str(ROOT / "notebooks")}},
            allow_errors=False,
        )
        client.execute()
        nbf.write(nb, OUT)
        print(f"executed and saved with outputs: {OUT}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
