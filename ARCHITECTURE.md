# Architecture

Technical documentation for the Automated Contract Audit & Vendor Compliance Pipeline,
written in the vocabulary of the course: **nodes**, **edges**, **state**, **agents**,
**tools**.

---

## 1. Why a state graph rather than a chain

Contract auditing is not linear. The researcher may need several searches before it has
coverage; the reviewer may reject a report and send it back; a high-risk contract must stop
and wait for a human, possibly for days. Each of those is a cycle or a branch, and a linear
chain expresses none of them.

The system is therefore a **LangGraph `StateGraph`**: nodes are actions, edges are routing
paths, and a single shared state object is threaded through every step and persisted after
each one.

## 2. State — the shared scratchpad

`AuditState` (`src/contract_audit/state.py`) is a `TypedDict` that every node reads and
writes. It is the only channel through which agents communicate.

| Group | Fields | Written by |
|---|---|---|
| Request | `thread_id`, `contract_uri`, `contract_id`, `requester`, `user_request` | caller |
| Document | `raw_text`, `clauses[]`, `vendor_name` | `intake` |
| Research | `retrieved_policies[]`, `research_notes`, `tool_iters`, `research_messages[]` | `policy_research` |
| Analysis | `risk_report`, `review_feedback[]`, `review_verdict`, `revision_count` | `risk_analyst`, `compliance_reviewer` |
| Security | `guardrail_events[]`, `blocked`, `block_reason` | guardrail nodes |
| Human | `approval_decision`, `awaiting_approval` | `human_approval` |
| Routing | `next_agent`, `status` | `coordinator` |
| Telemetry | `messages[]`, `tool_calls[]`, `errors[]`, `llm_calls`, `cost_usd`, `fallback_used`, `latency_ms` | all |
| Result | `ledger_entry_id`, `report_uri` | `audit_ledger` |

Fields annotated `Annotated[list[...], operator.add]` **accumulate** rather than overwrite,
so the message trail, tool-call log and guardrail events form an append-only history. The
ReAct scratchpad uses LangGraph's `add_messages` reducer.

`research_messages` is kept separate from `messages` deliberately: `messages` carries our
own `AgentMessage` envelopes (sender, recipient, intent), while `research_messages` holds
LangChain message objects because `ToolNode` operates on those.

## 3. Nodes — the actions

| Node | Kind | What it does |
|---|---|---|
| `input_guardrail` | guardrail | Scans the operator's request for direct prompt injection |
| `intake` | agent | Fetches the PDF from object storage, extracts text, detects vendor, segments clauses |
| `document_guardrail` | guardrail | Scans the **extracted contract text** for indirect injection |
| `coordinator` | agent | Supervisor; chooses the next specialist; enforces budget and revision caps |
| `policy_research` | agent | ReAct loop retrieving applicable corporate policies |
| `research_tools` | `ToolNode` | Executes the researcher's real tool calls |
| `risk_analyst` | agent | Scores clauses; emits a schema-validated `RiskReport` |
| `compliance_reviewer` | agent | Reflexion critic; approves or requests revision |
| `output_guardrail` | guardrail | Masks PII across the report before any human sees it |
| `human_approval` | HITL | Calls `interrupt()`; suspends the graph pending a decision |
| `auto_approve` | node | Approves sub-HIGH contracts, recording that it was automated |
| `audit_ledger` | agent | Commits the hash-chained record; archives the report |
| `quarantine` | terminal | Terminal state for blocked or rejected runs; commits nothing |

## 4. Edges — the routing paths

Six conditional edges. Each is a plain function of state, unit-tested independently of the
graph (`tests/test_graph_routing.py`).

| From | Function | Branches |
|---|---|---|
| `input_guardrail` | `route_after_guardrail` | `quarantine` \| `intake` |
| `document_guardrail` | `route_after_guardrail` | `quarantine` \| `coordinator` |
| `coordinator` | `route_from_coordinator` | `policy_research` \| `risk_analyst` \| `compliance_reviewer` \| `output_guardrail` \| `quarantine` |
| `policy_research` | `route_research` | `research_tools` \| `coordinator` |
| `output_guardrail` | `route_after_output_guardrail` | `human_approval` \| `auto_approve` |
| `human_approval` | `route_after_approval` | `audit_ledger` \| `quarantine` |

```mermaid
graph TD;
	__start__([start]);
	input_guardrail(input_guardrail);
	intake(intake);
	document_guardrail(document_guardrail);
	coordinator(coordinator);
	policy_research(policy_research);
	research_tools(research_tools);
	risk_analyst(risk_analyst);
	compliance_reviewer(compliance_reviewer);
	output_guardrail(output_guardrail);
	human_approval(human_approval);
	auto_approve(auto_approve);
	audit_ledger(audit_ledger);
	quarantine(quarantine);
	__end__([end]);
	__start__ --> input_guardrail;
	input_guardrail -.blocked.-> quarantine;
	input_guardrail -.clean.-> intake;
	intake --> document_guardrail;
	document_guardrail -.blocked.-> quarantine;
	document_guardrail -.clean.-> coordinator;
	coordinator -.research.-> policy_research;
	coordinator -.analyze.-> risk_analyst;
	coordinator -.review.-> compliance_reviewer;
	coordinator -.finalize.-> output_guardrail;
	coordinator -.abort.-> quarantine;
	policy_research -.tool call.-> research_tools;
	research_tools --> policy_research;
	policy_research -.done.-> coordinator;
	risk_analyst --> coordinator;
	compliance_reviewer --> coordinator;
	output_guardrail -.risk >= HIGH.-> human_approval;
	output_guardrail -.risk < HIGH.-> auto_approve;
	human_approval -.approved.-> audit_ledger;
	human_approval -.rejected.-> quarantine;
	auto_approve --> audit_ledger;
	audit_ledger --> __end__;
	quarantine --> __end__;
```

### The two loops, and why they terminate

**Loop 1 — ReAct** (`policy_research ⇄ research_tools`)

The researcher reasons about which clause still lacks policy coverage (Thought), issues a
real tool call (Action), reads the returned policy text (Observation), and repeats. It ends
when the model stops requesting tools — or, at `MAX_TOOL_ITERS`, when **the tools are
unbound from the model**, so its only possible next output is a final answer. Termination
does not depend on the model choosing to stop.

**Loop 2 — Reflexion** (`compliance_reviewer → coordinator → risk_analyst → coordinator → compliance_reviewer`)

The reviewer critiques the analyst's report. On rejection, `revision_count` increments and
the coordinator routes back to the analyst, which sees its previous report *and* the
critique. It ends on approval, or at `MAX_REVISIONS`, where the report proceeds with the
reviewer's outstanding concern recorded rather than silently dropped.

Both loops return through the coordinator rather than jumping directly between workers,
which keeps all routing in one auditable place.

**Global bound.** Before each delegation the coordinator checks cumulative spend against
`BUDGET_USD_PER_RUN` and aborts the run if exhausted — a bound that holds regardless of
which loop the run is in.

## 5. Agents and coordination strategy

**Strategy: hierarchical delegation.** The `coordinator` is the only node that decides who
runs next. Workers write results to shared state and return control; none of them calls
another. Adding a specialist means teaching the coordinator one more route, not editing the
other agents.

Routing is **deterministic**. Delegation here is control flow over a small, fully
enumerable set of options, so a rule-based supervisor is more reliable and cheaper than
asking a model — and, importantly, it cannot be argued into a different route by text
inside the contract. `decide_route(state)` is a pure function, tested directly.

Agents exchange `AgentMessage` envelopes carrying `sender`, `recipient`, `intent`,
`content` and a structured `payload`. This is deliberately not free-form chat: the
coordination trail is machine-readable after the fact.

### Reasoning patterns

| Pattern | Where | How it manifests |
|---|---|---|
| **ReAct** | `policy_research` | Thought → Action (real `ToolNode` call) → Observation, bounded |
| **Reflexion** | `compliance_reviewer` → `risk_analyst` | Critique fed back with the previous report in context |
| **Hierarchical delegation** | `coordinator` | Supervisor routes; workers never call each other |

Short-term memory is the shared state: on a revision pass the analyst receives its own
previous findings and the reviewer's feedback, not a blank slate.

## 6. Tools

All four perform genuine I/O.

| Tool | Module | Implementation |
|---|---|---|
| Object storage | `tools/storage.py` | boto3 → MinIO/S3, with a filesystem driver behind the same interface |
| PDF parsing | `tools/pdf.py` | `pypdf` extraction, clause segmentation, vendor detection |
| Policy retrieval | `tools/policy_rag.py` | Persistent ChromaDB collection; BM25 lexical fallback |
| Audit ledger | `tools/ledger.py` | Append-only SQLite with a SHA-256 hash chain |

The researcher's three ReAct tools — `search_policies`, `get_policy`, `list_policies` — are
LangChain `@tool` functions dispatched by a `ToolNode`, i.e. genuine function calling.

Storage driver selection is attempted against MinIO first and degrades to the local driver
with a logged reason, so a run never fails because a container is down. Which driver served
a run is visible in `/healthz` and the logs.

## 7. Guardrails

Five enforcement points. Each **acts** — blocks, masks, or forces a revision — and emits a
`GuardrailEvent` into state.

| # | Guardrail | Stage | Action |
|---|---|---|---|
| 1 | Input injection scan | operator request | BLOCK → quarantine |
| 2 | Document injection scan | extracted contract text | BLOCK → quarantine |
| 3 | PII masking | report output | MASK in place |
| 4 | Schema + semantic validation | report output | Drop hallucinated references; recompute overall risk |
| 5 | Citation policy filter | report output | Force a Reflexion revision |

Guardrail 2 is the one that matters most for this system: the vendor controls the contract
text, so instructions written into the PDF are the realistic attack. Full threat model in
[SECURITY.md](SECURITY.md).

## 8. Persistence and human-in-the-loop

State is checkpointed to SQLite (`SqliteSaver`) after every node, keyed by `thread_id`.

`human_approval` calls LangGraph's `interrupt()`, which suspends the graph. The process may
then exit or crash. Resuming supplies the decision:

```python
graph.invoke(Command(resume={"decision": "approve", "reviewer": "..."}), config)
```

The CLI splits this across two commands (`run` and `resume`) precisely because they are
different processes — that is what makes the durability claim demonstrable rather than
asserted. `tests/test_persistence.py::test_run_survives_process_restart` discards the
compiled graph and the connection entirely and rebuilds from the file.

Custom state types are registered on the serializer's msgpack allowlist, so only those
classes may be reconstructed from a checkpoint file.

**Who needs a human:** `RiskReport.requires_human_approval()` returns true at HIGH or above.
That decision is policy, enforced by a conditional edge, not left to a model.

## 9. Observability

| Signal | Implementation |
|---|---|
| **Logs** | `structlog` JSON lines → `logs/agent.jsonl`, filtered to this application's records so the file stays valid JSONL |
| **Metrics** | `prometheus_client` on a dedicated registry, exposed at `/metrics` |
| **Traces** | LangSmith, activated only when `LANGCHAIN_API_KEY` is present |

Key metrics: `agent_tool_calls_total{tool,status}`, `agent_node_latency_seconds{node}`,
`agent_llm_cost_usd_total{model}`, `agent_guardrail_blocks_total{type}`,
`agent_llm_failures_total{model,reason}`, `agent_hitl_pauses_total`,
`agent_revision_loops_total`, `agent_runs_total{outcome}`.

Every recorder swallows its own exceptions: instrumentation must never be the reason an
audit fails.

## 10. Resilience

Three LLM tiers, in order: **primary model** → **fallback model** → **deterministic
rule-based analyzer** which encodes each policy's red flags as regular expressions. A run
always produces a defensible result. Runs served by a lower tier are marked
`fallback_used`, and the degraded summary says so rather than passing itself off as a full
model review.

Rate limits are handled by parsing the provider's own stated wait from the 429 body — a
per-minute limit is a pause, not a failure. A per-day quota is treated differently: waiting
cannot clear it, so the router changes tier immediately.

## 11. Deployment

`docker compose up -d` runs three services:

| Service | Role |
|---|---|
| `app` | FastAPI + the agent graph, `python:3.13-slim`, unprivileged user, healthcheck |
| `minio` (+ `minio-init`) | Simulated cloud bucket, pre-seeded with the sample contracts |
| `prometheus` | Scrapes `app:8000/metrics` |

Named volumes hold checkpoints, the ledger and the Chroma index, so state survives
container replacement. Read-only reference data ships at `/app/policies` rather than under
`/app/data`, because a volume mounted at `/app/data` would otherwise hide it.

## 12. Rubric traceability

| Deliverable | Where it lives | Evidence |
|---|---|---|
| **D1** Agentic reasoning & tool use | `agents/`, `tools/` | Notebook §1 and the ReAct trace |
| **D2** Graph orchestration | `graph.py` | Notebook §2; `tests/test_graph_routing.py` |
| **D3** Multi-agent & roles | `agents/` | Notebook §3 message trail |
| **D4** Security & observability | `guardrails/`, `observability/` | Notebook §4; `tests/test_guardrails.py` |
| **D5** Persistence, HITL, cloud | `graph.py`, `agents/hitl.py`, `docker-compose.yml` | Notebook §5; `tests/test_persistence.py`; `evidence/` |
| **D6** Documentation & evidence | this file, `README.md`, `SECURITY.md` | `notebooks/capstone_demo.ipynb`, executed with outputs |

## 13. Known limitations

- **Clause segmentation is regex-based.** It handles numbered contracts and falls back to
  paragraph splitting, but an unusual layout will segment coarsely. Scanned PDFs are
  rejected outright rather than silently mis-parsed — OCR is out of scope.
- **The injection guard is signature and heuristic based.** It normalises Unicode, strips
  zero-width characters and decodes base64, and blocks on aggregate score. A sufficiently
  novel phrasing could still pass it, which is why the analyst prompt also treats contract
  text as untrusted data and the reviewer independently re-reads the clauses.
- **Retrieval quality bounds analysis quality.** The analyst can only cite policies the
  researcher retrieved. The corpus here is eight synthetic policies.
- **The Reflexion reviewer's strictness is model-dependent.** The reviewer is given the
  full text of every policy the report cites, so its critique is evidence-based rather
  than guessed — an earlier version received only the list of valid identifiers and
  produced confidently wrong objections about what a policy said. Even with the text
  supplied, the smaller fallback model (`llama-3.1-8b-instant`) tends to keep requesting
  finer-grained citations when the cited policy already supports the finding, and so
  exhausts `MAX_REVISIONS` rather than approving. The revision cap is what bounds this;
  the report then proceeds with the reviewer's outstanding concern recorded. On the
  primary model the loop terminates by approval far more often.
- **The ReAct researcher can be superseded mid-loop.** If the model tier becomes
  unavailable partway through the reasoning loop — which happens routinely on a free API
  plan's per-minute or per-day quota — the agent falls back to deterministic retrieval and
  the partial ReAct results are discarded. The handoff message and `research_notes` state
  this explicitly (`"superseded a partial ReAct run of N iteration(s)"`), because otherwise
  the state contradicts itself: a populated ReAct scratchpad alongside policies that came
  from the non-agentic path.
- **Cost accounting is derived, not billed.** Token usage is converted with a static rate
  table; it will drift if provider prices change.
- **Single-node deployment.** SQLite checkpointing suits one replica. Horizontal scaling
  would need PostgresSaver — the checkpointer is swappable in one function.
