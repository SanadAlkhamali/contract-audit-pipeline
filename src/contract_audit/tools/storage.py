"""Simulated cloud object storage.

Two interchangeable drivers behind one interface:

* ``S3ObjectStore``    - talks to MinIO (or real S3) over boto3. This is the
  "vendor uploads a contract into a cloud bucket" path.
* ``LocalObjectStore`` - a filesystem stand-in used when no endpoint is
  configured or MinIO is unreachable, so the pipeline still runs on a laptop
  with nothing else booted.

Selection happens once at startup and is logged, so it is always clear from the
evidence trail which driver served a run.
"""

from __future__ import annotations

import io
import time
from pathlib import Path
from typing import Protocol, runtime_checkable

from contract_audit.config import get_settings
from contract_audit.observability.logging import get_logger

log = get_logger("contract_audit.tools.storage")


@runtime_checkable
class ObjectStore(Protocol):
    """Minimal object-storage contract used by the agents."""

    scheme: str

    def put(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> str: ...
    def get(self, key: str) -> bytes: ...
    def exists(self, key: str) -> bool: ...
    def list_keys(self, prefix: str = "") -> list[str]: ...
    def uri_for(self, key: str) -> str: ...


class LocalObjectStore:
    """Filesystem-backed stand-in for an S3 bucket."""

    scheme = "file"

    def __init__(self, root: Path | None = None) -> None:
        settings = get_settings()
        settings.ensure_dirs()
        self.root = root or settings.uploads_dir
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def put(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> str:
        self._path(key).write_bytes(data)
        log.info("object_put", driver="local", key=key, bytes=len(data))
        return self.uri_for(key)

    def get(self, key: str) -> bytes:
        path = self._path(key)
        if not path.exists():
            raise FileNotFoundError(f"no such object: {key}")
        data = path.read_bytes()
        log.info("object_get", driver="local", key=key, bytes=len(data))
        return data

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def list_keys(self, prefix: str = "") -> list[str]:
        return sorted(
            str(p.relative_to(self.root)).replace("\\", "/")
            for p in self.root.rglob("*")
            if p.is_file() and str(p.relative_to(self.root)).replace("\\", "/").startswith(prefix)
        )

    def uri_for(self, key: str) -> str:
        return f"file://{(self.root / key).as_posix()}"


class S3ObjectStore:
    """MinIO / S3 driver. Creates the bucket on first use if absent."""

    scheme = "s3"

    def __init__(self) -> None:
        import boto3
        from botocore.config import Config

        settings = get_settings()
        self.bucket = settings.s3_bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            region_name=settings.s3_region,
            config=Config(
                signature_version="s3v4",
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=3,
                read_timeout=10,
            ),
        )
        self._ensure_bucket()

    def _ensure_bucket(self) -> None:
        from botocore.exceptions import ClientError

        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError:
            self.client.create_bucket(Bucket=self.bucket)
            log.info("bucket_created", bucket=self.bucket)

    def put(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> str:
        started = time.perf_counter()
        self.client.upload_fileobj(
            io.BytesIO(data), self.bucket, key, ExtraArgs={"ContentType": content_type}
        )
        log.info(
            "object_put",
            driver="s3",
            bucket=self.bucket,
            key=key,
            bytes=len(data),
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return self.uri_for(key)

    def get(self, key: str) -> bytes:
        started = time.perf_counter()
        buffer = io.BytesIO()
        self.client.download_fileobj(self.bucket, key, buffer)
        data = buffer.getvalue()
        log.info(
            "object_get",
            driver="s3",
            bucket=self.bucket,
            key=key,
            bytes=len(data),
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return data

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError:
            return False

    def list_keys(self, prefix: str = "") -> list[str]:
        response = self.client.list_objects_v2(Bucket=self.bucket, Prefix=prefix)
        return sorted(obj["Key"] for obj in response.get("Contents", []))

    def uri_for(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"


_STORE: ObjectStore | None = None


def get_object_store(*, force_local: bool = False) -> ObjectStore:
    """Return the process-wide object store, preferring MinIO when reachable."""
    global _STORE
    if _STORE is not None and not force_local:
        return _STORE

    settings = get_settings()
    if not force_local and settings.use_object_store:
        try:
            _STORE = S3ObjectStore()
            log.info(
                "object_store_selected",
                driver="s3",
                endpoint=settings.s3_endpoint_url,
                bucket=settings.s3_bucket,
            )
            return _STORE
        except Exception as exc:  # noqa: BLE001 - degrade rather than fail the run
            log.warning(
                "object_store_unreachable",
                endpoint=settings.s3_endpoint_url,
                error=str(exc)[:200],
                falling_back_to="local",
            )

    _STORE = LocalObjectStore()
    log.info("object_store_selected", driver="local", root=str(_STORE.root))
    return _STORE


def reset_object_store() -> None:
    """Drop the cached driver. Used by tests and by the notebook demo."""
    global _STORE
    _STORE = None


def parse_uri(uri: str) -> tuple[str, str]:
    """Split a ``s3://bucket/key`` or ``file:///path`` URI into (scheme, key)."""
    if uri.startswith("s3://"):
        _, _, rest = uri.partition("s3://")
        _, _, key = rest.partition("/")
        return "s3", key
    if uri.startswith("file://"):
        return "file", uri[len("file://") :]
    return "path", uri
