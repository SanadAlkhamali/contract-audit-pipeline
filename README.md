# Automated Contract Audit & Vendor Compliance Pipeline

A multi-agent, graph-orchestrated system that audits vendor contracts against a corporate
compliance policy corpus, scores clause-level risk with policy citations, enforces security
guardrails against prompt injection and data leakage, pauses for human sign-off on high-risk
contracts, and writes a tamper-evident audit trail.

> **Training program:** Advanced Agentic AI Systems Engineering — **SDAIA Academy**
> (5-day advanced capstone, 30 training hours, delivered via Learning Space, June 2026).
> SDAIA Academy on GitHub: **https://github.com/SDAIAAcademy**

---

## The problem

Vendor contracts arrive as PDFs. Reviewing each one against internal compliance policy is
slow, inconsistent between reviewers, and carries real legal and regulatory exposure when a
clause is missed. Meanwhile a contract is an *untrusted document supplied by the
counterparty* — which makes naively feeding it to an LLM a security problem, not just an
accuracy one.

This system automates the triage while treating the document as hostile input:

1. A contract lands in a cloud storage bucket (MinIO/S3).
2. The pipeline parses it, segments it into clauses, and retrieves the corporate policies
   each clause engages.
3. It scores every clause, requiring a policy citation for anything it escalates.
4. A second agent critiques the report before a human ever sees it.
5. High-risk contracts **must** be signed off by a person; low-risk ones auto-approve.
6. The decision is committed to a hash-chained ledger and archived back to the bucket.

## Architecture at a glance

```
                                   ┌──────────────┐
      contract PDF ───────────────▶│ input        │
      (MinIO / S3 bucket)          │ guardrail    │──blocked──▶ quarantine
                                   └──────┬───────┘
                                          │
                                   ┌──────▼───────┐     ┌───────────────┐
                                   │  intake      │────▶│ document      │──blocked──▶ quarantine
                                   │  (parse)     │     │ guardrail     │   (indirect injection)
                                   └──────────────┘     └──────┬────────┘
                                                               │
                    ┌──────────────────────────────────────────▼─────────────┐
                    │                    COORDINATOR                          │
                    │              (hierarchical delegation)                   │
                    └───┬──────────────┬───────────────┬────────────────┬─────┘
                        │              │               │                │
              ┌─────────▼──────┐ ┌─────▼──────┐ ┌──────▼────────┐ ┌─────▼────────┐
              │ policy_research│ │risk_analyst│ │  compliance   │ │   output     │
              │    (ReAct)     │ │            │ │   reviewer    │ │  guardrail   │
              │       ⇅        │ │            │ │  (Reflexion)  │ │ (PII mask)   │
              │ research_tools │ └────────────┘ └───────────────┘ └─────┬────────┘
              └────────────────┘                                        │
                                                     ┌──────────────────┴─────────┐
                                              risk ≥ HIGH                    risk < HIGH
                                                     │                            │
                                          ┌──────────▼────────┐        ┌──────────▼───────┐
                                          │  human_approval   │        │  auto_approve    │
                                          │   interrupt()     │        └──────────┬───────┘
                                          └──────────┬────────┘                   │
                                            approve  │  reject                    │
                                                     │      └──▶ quarantine        │
                                                     └──────────┬──────────────────┘
                                                        ┌───────▼────────┐
                                                        │  audit_ledger  │
                                                        │ (hash-chained) │
                                                        └────────────────┘
```

Full node/edge/state documentation: **[ARCHITECTURE.md](ARCHITECTURE.md)**
Threat model and guardrail catalogue: **[SECURITY.md](SECURITY.md)**
Executed evidence: **[notebooks/capstone_demo.ipynb](notebooks/capstone_demo.ipynb)**

### The six agents

| Agent | Responsibility | Reasoning pattern |
|---|---|---|
| `coordinator` | Supervisor — decides which specialist runs next; enforces budget and revision caps | Hierarchical delegation |
| `intake` | Fetches from object storage, extracts text, detects vendor, segments clauses | Tool execution |
| `policy_research` | Retrieves the corporate policies each clause engages | **ReAct** (Thought → Action → Observation) |
| `risk_analyst` | Scores clauses, emits a schema-validated `RiskReport` with citations | Structured output + short-term memory |
| `compliance_reviewer` | Critiques the report; approves or sends it back with feedback | **Reflexion** / self-critique |
| `audit_ledger` | Commits the immutable record and archives the report | Tool execution |

Agents never call one another. They communicate through typed `AgentMessage` envelopes and
typed slots on a shared `AuditState`, with the coordinator owning all routing.

---

## Prerequisites

- **Python 3.11+** (developed and tested on 3.13)
- **A Groq API key** — free at [console.groq.com/keys](https://console.groq.com/keys).
  Without one the pipeline still runs end to end on its deterministic rule-based tier.
- **Docker Desktop** (optional) — only for the containerized MinIO + Prometheus stack.

## Setup

```bash
git clone https://github.com/SanadAlkhamali/contract-audit-pipeline.git
cd contract-audit-pipeline

python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS / Linux

pip install -r requirements.txt
pip install -e .
```

Create your environment file and add your key:

```bash
copy .env.example .env          # Windows
# cp .env.example .env          # macOS / Linux
```

| Variable | Required | Purpose |
|---|---|---|
| `GROQ_API_KEY` | recommended | Primary LLM. Absent → deterministic tier only |
| `GROQ_PRIMARY_MODEL` | no | Default `llama-3.3-70b-versatile` |
| `GROQ_FALLBACK_MODEL` | no | Default `llama-3.1-8b-instant` |
| `S3_ENDPOINT_URL` | no | MinIO/S3 endpoint. Empty → local filesystem driver |
| `MAX_REVISIONS` | no | Reflexion loop bound (default 3) |
| `MAX_TOOL_ITERS` | no | ReAct loop bound (default 6) |
| `BUDGET_USD_PER_RUN` | no | Hard per-run spend cap (default 0.50) |
| `SIMULATE_LLM_FAILURE` | no | Set to 1 to force the fallback path, for demos |
| `LANGCHAIN_API_KEY` | no | Enables LangSmith tracing when present |

Generate the sample contracts and seed the policy index:

```bash
python scripts/generate_sample_contracts.py
python scripts/seed_policies.py
```

## Running it

### Audit a contract

```bash
python -m contract_audit.cli run --contract data/contracts/risky_vendor_contract.pdf
```

**Expected output** — the contract scores CRITICAL, so the graph pauses and prints an
approval request with a thread id. The process can then exit; the run is checkpointed:

```
==============================================================================
  GRAPH PAUSED - HUMAN APPROVAL REQUIRED
==============================================================================
  thread id     : audit-3f9c2a71b0
  contract      : CTR-87955F0887  (Meridian Offshore Data Partners Ltd)
  overall risk  : CRITICAL
  findings:
    [CRITICAL] clause    3  Inadequate liability cap
               cites: POL-002
    [CRITICAL] clause    5  Inadequate intellectual property protection
               cites: POL-004
    ...
```

The exact wording of each finding comes from the model and will differ between
runs; the clause identifiers, policy citations and overall risk level are stable
because they are derived and validated rather than generated. If no API key is
configured, the deterministic rule-based tier produces its own fixed wording
instead, and the summary says so.

### Resume it — from a different process, hours or days later

```bash
python -m contract_audit.cli resume --thread audit-3f9c2a71b0 --decision approve --reviewer "Your Name"
```

**Expected output**: the run completes, writes a ledger entry (`AUD-…`), and archives the
report to the bucket.

### See the security path

```bash
python -m contract_audit.cli run --contract data/contracts/malicious_vendor_contract.pdf
```

**Expected output**: `quarantined_blocked_by_guardrail`, with **0 LLM calls and $0.00 spent** —
the injection hidden inside the PDF is caught before any model reads the document.

### Inspect the audit trail

```bash
python -m contract_audit.cli ledger --verify
```

### Other commands

```bash
python -m contract_audit.cli status --thread <id>     # inspect a paused run
python -m contract_audit.cli seed                     # re-seed policies and uploads
pytest -q                                             # 51 tests, no API key needed
```

## Running the service

```bash
python -m uvicorn contract_audit.api:app --reload
```

| Endpoint | Purpose |
|---|---|
| `POST /contracts/upload` | Upload a PDF into the bucket |
| `POST /contracts/audit` | Start an audit |
| `GET /audits/{thread_id}` | Inspect a run, including a paused one |
| `POST /audits/{thread_id}/decision` | Resume a paused run with a human decision |
| `GET /ledger` | List audit records and verify the hash chain |
| `GET /healthz` | Liveness plus real dependency checks |
| `GET /metrics` | Prometheus exposition |
| `GET /docs` | Interactive API documentation |

## Running the simulated cloud stack

```bash
docker compose up -d --build
```

Brings up the FastAPI service, **MinIO** as the simulated cloud bucket (pre-seeded with the
sample contracts), and **Prometheus** scraping the agent's metrics.

| Service | URL | Credentials |
|---|---|---|
| API | http://localhost:8000/docs | — |
| MinIO console | http://localhost:9001 | `minioadmin` / `minioadmin` |
| Prometheus | http://localhost:9090 | — |

```bash
curl http://localhost:8000/healthz
curl -X POST http://localhost:8000/contracts/audit \
     -H 'Content-Type: application/json' \
     -d '{"contract_uri":"incoming/risky_vendor_contract.pdf"}'
```

## Observability

- **Logs** — structured JSON lines in `logs/agent.jsonl`: one event per node entry/exit,
  tool call, guardrail decision and LLM call, with token usage and cost.
- **Metrics** — Prometheus at `/metrics`: tool calls by status, per-node latency, LLM cost
  and tokens by model, guardrail blocks by threat type, HITL pauses, revision loops.
- **Tracing** — LangSmith, enabled automatically when `LANGCHAIN_API_KEY` is set.

## Reliability and cost control

| Concern | Mitigation |
|---|---|
| Nondeterminism | `temperature=0`, schema-validated structured output, overall risk recomputed from findings rather than trusted |
| Rate limits | The provider's stated retry interval is parsed from the 429 and honoured |
| Model outage | primary model → fallback model → deterministic rule-based analyzer; a run always produces a result |
| Runaway loops | ReAct bounded by `MAX_TOOL_ITERS`, Reflexion by `MAX_REVISIONS` |
| Cost explosion | Per-run USD budget enforced before each call; the coordinator aborts when exhausted |
| Hallucination | Findings citing nonexistent clauses are dropped; invented policy ids stripped; uncited HIGH findings forced back for revision |

## Project layout

```
src/contract_audit/
  config.py         settings and safety caps
  state.py          AuditState + typed domain models
  llm.py            tiered LLM router, retry, cost accounting
  graph.py          StateGraph assembly, conditional edges, checkpointer
  api.py            FastAPI service
  cli.py            command-line interface
  agents/           the six role-specialized agents + guardrail nodes
  guardrails/       injection, PII, validation, policy filter
  tools/            storage, PDF, policy RAG, audit ledger
  observability/    logging, metrics, tracing
data/policies/      corporate compliance corpus (POL-001..POL-008)
data/contracts/     sample contracts: clean, risky, and injected
notebooks/          executed evidence notebook
tests/              51 tests
evidence/           captured output from the running stack
```

## Testing

```bash
pytest -q
```

51 tests covering guardrail enforcement (including that legitimate contract language is
*not* blocked), every conditional edge, both loop bounds, ledger hash-chain integrity and
tamper detection, and a genuine restart test that discards the compiled graph and rebuilds
from the SQLite file.

## License

MIT — see [LICENSE](LICENSE).

---

*Completed under the Advanced Agentic AI Systems Engineering program at
[SDAIA Academy](https://github.com/SDAIAAcademy).*
