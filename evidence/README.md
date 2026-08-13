# Evidence

Captured output from real runs. Nothing here is hand-written.

| File | Produced by | What it shows |
|---|---|---|
| `docker-stack.txt` | `scripts/capture_evidence.py` (against the running stack) | `docker compose ps` with all three services healthy, containerized `/healthz` reporting `driver: s3`, the MinIO bucket listing, and Prometheus active targets with `health=UP` |
| `docker-metrics.txt` | `curl http://localhost:8000/metrics` | Prometheus exposition scraped from the containerized service |
| `docker-app-logs.txt` | `docker compose logs app` | Application logs from inside the container, including a HITL resume served over HTTP |
| `api-ledger.json` | `curl http://localhost:8000/ledger` | The audit trail with its hash chain verified through the API |
| `api-metrics.txt` | `curl http://localhost:8000/metrics` | Metrics from the locally-run service |

## Reproducing

```bash
docker compose up -d --build
python scripts/capture_evidence.py
```

`capture_evidence.py` writes each block with the exact command that produced it and a UTC
timestamp, and exits non-zero if the stack is unreachable — so a stale file is never
silently presented as a fresh capture.

## Provenance note

These files were captured during a verified stack run in which:

- all three containers (`app`, `minio`, `prometheus`) reported healthy,
- a contract was audited **inside the container**, read from the MinIO bucket,
- the run paused at the human-approval interrupt and was resumed over HTTP
  (`POST /audits/{thread_id}/decision`),
- the resulting report was written back to MinIO
  (`s3://vendor-contracts/audits/CTR-…/AUD-….json`),
- and Prometheus reported the `contract-audit-app` target as `UP` while returning real
  agent metrics.

The notebook's §5e prints `docker-stack.txt` rather than shelling out to Docker from a
kernel, so the notebook remains executable on a machine with no Docker installed.
