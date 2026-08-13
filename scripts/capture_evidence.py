"""Capture evidence from the running containerized stack.

Every artefact under ``evidence/`` is produced by this script, so the cloud
deployment evidence is reproducible rather than transcribed by hand. Each
captured block records the exact command that produced it and a UTC timestamp.

    docker compose up -d --build
    python scripts/capture_evidence.py

Exits non-zero if the stack is not reachable, so a stale evidence file is never
silently passed off as a fresh capture.
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence"

API = "http://localhost:8000"
PROMETHEUS = "http://localhost:9090"
COMPOSE_NETWORK = "engineering_agents_project_daico_audit-net"


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def run(cmd: list[str], *, timeout: int = 120) -> str:
    """Run a command and return its output, annotated with what was run."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(ROOT))
        body = (proc.stdout or "") + (proc.stderr or "")
        return body.strip() or "(no output)"
    except subprocess.TimeoutExpired:
        return f"(timed out after {timeout}s)"
    except FileNotFoundError:
        return f"(command not found: {cmd[0]})"


def http(url: str, *, timeout: int = 30) -> str:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace").strip()
    except (urllib.error.URLError, OSError) as exc:
        return f"(unreachable: {exc})"


def section(title: str, command: str, body: str) -> str:
    bar = "=" * 78
    return f"{bar}\n{title}\n$ {command}\ncaptured {_stamp()}\n{bar}\n{body}\n"


def main() -> int:
    EVIDENCE.mkdir(parents=True, exist_ok=True)

    health = http(f"{API}/healthz")
    if health.startswith("(unreachable"):
        print(f"ERROR: the API at {API} is not reachable.")
        print("Bring the stack up first:  docker compose up -d --build")
        return 1

    blocks = [
        section(
            "DOCKER VERSION",
            "docker version --format '{{.Client.Version}} / {{.Server.Version}}'",
            run(["docker", "version", "--format", "client {{.Client.Version}} / server {{.Server.Version}}"]),
        ),
        section(
            "COMPOSE SERVICES",
            "docker compose ps",
            run(["docker", "compose", "ps", "--format", "{{.Name}}\t{{.Status}}\t{{.Image}}"]),
        ),
        section("CONTAINERIZED HEALTH CHECK", f"curl {API}/healthz", health),
        section(
            "MINIO BUCKET CONTENTS (simulated cloud storage)",
            "mc ls --recursive local/vendor-contracts",
            run(
                [
                    "docker", "run", "--rm", "--network", COMPOSE_NETWORK,
                    "--entrypoint", "sh", "minio/mc:latest", "-c",
                    "mc alias set local http://minio:9000 minioadmin minioadmin >/dev/null 2>&1 && "
                    "mc ls --recursive local/vendor-contracts",
                ]
            ),
        ),
        section(
            "PROMETHEUS ACTIVE TARGETS",
            f"curl {PROMETHEUS}/api/v1/targets?state=active",
            _format_targets(http(f"{PROMETHEUS}/api/v1/targets?state=active")),
        ),
        section("AUDIT LEDGER VIA API", f"curl {API}/ledger", _format_ledger(http(f"{API}/ledger"))),
    ]

    stack = EVIDENCE / "docker-stack.txt"
    stack.write_text("\n".join(blocks), encoding="utf-8")
    print(f"wrote {stack.relative_to(ROOT)}")

    metrics = EVIDENCE / "docker-metrics.txt"
    metrics.write_text(
        f"# captured {_stamp()} from {API}/metrics\n" + http(f"{API}/metrics"),
        encoding="utf-8",
    )
    print(f"wrote {metrics.relative_to(ROOT)}")

    logs = EVIDENCE / "docker-app-logs.txt"
    logs.write_text(
        f"# captured {_stamp()}  $ docker compose logs app --tail 60\n"
        + run(["docker", "compose", "logs", "app", "--tail", "60"]),
        encoding="utf-8",
    )
    print(f"wrote {logs.relative_to(ROOT)}")

    return 0


def _format_targets(raw: str) -> str:
    try:
        targets = json.loads(raw)["data"]["activeTargets"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return raw
    return "\n".join(
        f"  {t['labels'].get('job', '?'):24s} {t['scrapeUrl']:36s} health={t['health'].upper()}"
        for t in targets
    )


def _format_ledger(raw: str) -> str:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    lines = [f"  entries: {data.get('count')}   chain: {data.get('chain')}"]
    for entry in data.get("entries", []):
        lines.append(
            f"  seq={entry['seq']:<3} {entry['entry_id']}  {entry['overall_risk']:<8} "
            f"{entry['decision']:<8} by {entry['reviewer'][:24]:<24} "
            f"hash={entry['entry_hash'][:12]} prev={entry['prev_hash'][:12]}"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
