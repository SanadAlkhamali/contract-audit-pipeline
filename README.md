# Automated Contract Audit & Vendor Compliance Pipeline

A multi-agent, graph-orchestrated system that audits vendor contracts against a corporate
compliance policy corpus, scores clause-level risk, enforces security guardrails, pauses for
human sign-off on high-risk contracts, and writes an immutable audit trail.

Built as the capstone for **Advanced Agentic AI Systems Engineering**, SDAIA Academy.

> Full documentation is in [`ARCHITECTURE.md`](ARCHITECTURE.md) and [`SECURITY.md`](SECURITY.md).

## Status

Under active development. See the architecture document for the node/edge/agent design.

## Quick start

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
pip install -e .
copy .env.example .env   # then add your GROQ_API_KEY
```
