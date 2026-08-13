"""Central configuration, loaded from the environment / .env file.

Every tunable the graph depends on lives here so that nodes never read
``os.environ`` directly. The safety caps (``max_revisions``, ``max_tool_iters``,
``budget_usd_per_run``) are what make the graph's loops provably terminating.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _project_root() -> Path:
    """Locate the writable application root.

    Walking up from this file works for a source checkout, but once the package
    is pip-installed the same walk lands inside site-packages - which is
    root-owned in the container, so writing checkpoints there fails. APP_HOME is
    the explicit answer; otherwise fall back to the working directory whenever
    the computed path is not a real checkout.
    """
    override = os.getenv("APP_HOME")
    if override:
        return Path(override)

    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "pyproject.toml").exists():
        return candidate
    return Path.cwd()


PROJECT_ROOT = _project_root()
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"
EVIDENCE_DIR = PROJECT_ROOT / "evidence"


class Settings(BaseSettings):
    """Runtime configuration for the contract audit pipeline."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- LLM ---
    groq_api_key: str = Field(default="", alias="GROQ_API_KEY")
    groq_primary_model: str = Field(
        default="llama-3.3-70b-versatile", alias="GROQ_PRIMARY_MODEL"
    )
    groq_fallback_model: str = Field(
        default="llama-3.1-8b-instant", alias="GROQ_FALLBACK_MODEL"
    )
    llm_timeout_seconds: int = Field(default=60, alias="LLM_TIMEOUT_SECONDS")
    llm_max_retries: int = Field(default=3, alias="LLM_MAX_RETRIES")

    # --- Simulated cloud object storage (MinIO / S3) ---
    s3_endpoint_url: str = Field(default="", alias="S3_ENDPOINT_URL")
    s3_access_key: str = Field(default="minioadmin", alias="S3_ACCESS_KEY")
    s3_secret_key: str = Field(default="minioadmin", alias="S3_SECRET_KEY")
    s3_bucket: str = Field(default="vendor-contracts", alias="S3_BUCKET")
    s3_region: str = Field(default="us-east-1", alias="S3_REGION")

    # --- Safety caps: these bound every loop in the state graph ---
    max_revisions: int = Field(default=3, alias="MAX_REVISIONS")
    max_tool_iters: int = Field(default=6, alias="MAX_TOOL_ITERS")
    budget_usd_per_run: float = Field(default=0.50, alias="BUDGET_USD_PER_RUN")

    # --- Fault injection, used to demonstrate the fallback path ---
    simulate_llm_failure: int = Field(default=0, alias="SIMULATE_LLM_FAILURE")

    # --- Optional tracing ---
    langchain_tracing_v2: bool = Field(default=False, alias="LANGCHAIN_TRACING_V2")
    langchain_api_key: str = Field(default="", alias="LANGCHAIN_API_KEY")
    langchain_project: str = Field(
        default="contract-audit-capstone", alias="LANGCHAIN_PROJECT"
    )

    # Read-only reference data ships in the image, while DATA_DIR is a mounted
    # volume for mutable state. Keeping them separable avoids the volume
    # shadowing the seeded policy corpus.
    policies_dir_override: str = Field(default="", alias="POLICIES_DIR")

    # --- Paths (derived, not read from env) ---
    @property
    def policies_dir(self) -> Path:
        if self.policies_dir_override:
            return Path(self.policies_dir_override)
        return DATA_DIR / "policies"

    @property
    def contracts_dir(self) -> Path:
        return DATA_DIR / "contracts"

    @property
    def uploads_dir(self) -> Path:
        """Local-filesystem stand-in for the object store when MinIO is absent."""
        return DATA_DIR / "uploads"

    @property
    def output_dir(self) -> Path:
        return DATA_DIR / "output"

    @property
    def chroma_dir(self) -> Path:
        return DATA_DIR / "chroma"

    @property
    def checkpoint_db(self) -> Path:
        return DATA_DIR / "checkpoints.sqlite"

    @property
    def ledger_db(self) -> Path:
        return DATA_DIR / "audit_ledger.sqlite"

    @property
    def log_file(self) -> Path:
        return LOGS_DIR / "agent.jsonl"

    @property
    def llm_available(self) -> bool:
        """True when a real Groq key is configured.

        When False the pipeline still runs end-to-end on the deterministic
        offline analyzer, so tests and CI never require network access.
        """
        return bool(self.groq_api_key and self.groq_api_key.startswith("gsk_"))

    @property
    def use_object_store(self) -> bool:
        """True when an S3-compatible endpoint (MinIO) is configured."""
        return bool(self.s3_endpoint_url)

    def ensure_dirs(self) -> None:
        """Create every runtime directory. Safe to call repeatedly."""
        for path in (
            DATA_DIR,
            LOGS_DIR,
            EVIDENCE_DIR,
            self.policies_dir,
            self.contracts_dir,
            self.uploads_dir,
            self.output_dir,
            self.chroma_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings singleton."""
    return Settings()
