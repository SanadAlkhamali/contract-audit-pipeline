# Evidence

Captured output from real runs of the system. No file here was composed by hand — but read
the provenance note below, because **these files predate `scripts/capture_evidence.py` and
were not produced by it.**

| File | How it was captured | What it shows |
|---|---|---|
| `docker-stack.txt` | Manually, command by command, against the running stack (predates `capture_evidence.py`) | `docker compose ps` with all three services healthy, containerized `/healthz` reporting `driver: s3`, the MinIO bucket listing, and Prometheus active targets with `health=up` |
| `docker-metrics.txt` | `curl http://localhost:8000/metrics` against the container | Prometheus exposition scraped from the containerized service |
| `docker-app-logs.txt` | `docker compose logs app` | Logs from inside the container, including a HITL resume served over HTTP |
| `api-ledger.json` | `curl http://localhost:8000/ledger` | The audit trail with its hash chain verified through the API |
| `api-metrics.txt` | `curl http://localhost:8000/metrics` | Metrics from the locally-run service |

## Provenance note — read this

`scripts/capture_evidence.py` was written *after* these files, to make the capture
reproducible. **It has not yet been run against a live stack:** the host's disk filled to
100%, which left the Docker daemon unresponsive, and the stack could not be brought back up
to re-capture. The files above are therefore the earlier manual captures.

They are straightforward to tell apart. `capture_evidence.py` writes a `$ <command>` line
and a `captured <UTC timestamp>` line into every block; none of the files above contain
those markers. Re-running the script against a healthy stack overwrites them in the
annotated format:

```bash
docker compose up -d --build
python scripts/capture_evidence.py
```

The script exits non-zero if the stack is unreachable, so a stale capture can never be
passed off as a fresh one.

## What the captured run actually showed

The stack these files came from was verified working end to end:

- all three containers (`app`, `minio`, `prometheus`) reported healthy;
- a contract was audited **inside the container**, read from the MinIO bucket;
- the run paused at the human-approval interrupt and was resumed over HTTP
  (`POST /audits/{thread_id}/decision`);
- the resulting report was written back to MinIO
  (`s3://vendor-contracts/audits/CTR-…/AUD-….json`);
- Prometheus reported the `contract-audit-app` target as `up` while returning real agent
  metrics.

The notebook's §5e prints `docker-stack.txt` rather than shelling out to Docker from a
kernel, so the notebook stays executable on a machine with no Docker installed.
