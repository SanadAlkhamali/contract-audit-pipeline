# syntax=docker/dockerfile:1

# Build stage: install dependencies into a virtualenv that gets copied forward,
# so build tooling never ships in the runtime image.
FROM python:3.13-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-deps .


# Runtime stage
FROM python:3.13-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    APP_HOME=/app \
    POLICIES_DIR=/app/policies

# Runs as an unprivileged user: the service handles untrusted vendor documents,
# so a container escape should not start from root.
RUN groupadd --system --gid 1001 audit \
 && useradd --system --uid 1001 --gid audit --create-home audit

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
# Reference data lives outside /app/data because /app/data is a mounted volume
# at runtime, and a volume mount would hide anything baked in underneath it.
COPY --chown=audit:audit data/policies ./policies
COPY --chown=audit:audit scripts ./scripts
COPY --chown=audit:audit pyproject.toml README.md ./

# Writable state: checkpoints, ledger, chroma index, logs, uploads.
RUN mkdir -p /app/data /app/logs /app/evidence && chown -R audit:audit /app

USER audit

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/healthz', timeout=4).status==200 else 1)"

# Invoked as a module rather than via the `uvicorn` console script: the script's
# generated entry point breaks against this uvicorn version, while -m resolves
# the CLI through the package itself.
CMD ["python", "-m", "uvicorn", "contract_audit.api:app", "--host", "0.0.0.0", "--port", "8000"]
