"""Resilient LLM access layer.

Three tiers of degradation, in order:

1. **Primary model** (Groq ``llama-3.3-70b-versatile``) with bounded retries and
   exponential backoff on transient failures.
2. **Fallback model** (Groq ``llama-3.1-8b-instant``) when the primary is
   exhausted, rate-limited, or unavailable.
3. **Deterministic offline analyzer** when no key is configured or every remote
   tier fails, so the pipeline degrades to a rule-based result instead of
   crashing mid-audit.

Token usage from each call is converted to USD against a per-model rate table so
that cost is a first-class, observable metric with an enforceable per-run cap.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Sequence, TypeVar

from pydantic import BaseModel, ValidationError

from contract_audit.config import get_settings
from contract_audit.observability.logging import get_logger

log = get_logger("contract_audit.llm")

T = TypeVar("T", bound=BaseModel)


class BudgetExceeded(RuntimeError):
    """Raised when a run's cumulative LLM spend passes the configured cap."""


class AllTiersFailed(RuntimeError):
    """Raised when primary, fallback and offline tiers have all been exhausted."""


# Groq published rates, USD per 1M tokens. Used for cost accounting only.
MODEL_RATES: dict[str, tuple[float, float]] = {
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "llama-3.1-8b-instant": (0.05, 0.08),
    "openai/gpt-oss-120b": (0.15, 0.75),
    "offline-deterministic": (0.0, 0.0),
}
_DEFAULT_RATE = (0.59, 0.79)


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Convert token usage into USD using the per-model rate table."""
    rate_in, rate_out = MODEL_RATES.get(model, _DEFAULT_RATE)
    return (prompt_tokens * rate_in + completion_tokens * rate_out) / 1_000_000


@dataclass
class LLMResult:
    """The outcome of one logical LLM request, including which tier served it."""

    content: str
    model: str
    tier: str  # "primary" | "fallback" | "offline"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    attempts: int = 1
    errors: list[str] = field(default_factory=list)

    @property
    def used_fallback(self) -> bool:
        return self.tier != "primary"


class _TransientLLMError(RuntimeError):
    """Internal marker for an error worth retrying."""


_RETRY_AFTER = re.compile(
    r"(?:try again in|retry[- ]after[\":\s]+)\s*([0-9]+(?:\.[0-9]+)?)\s*(ms|s|seconds?)?",
    re.IGNORECASE,
)


def retry_after_seconds(exc: BaseException) -> float | None:
    """Extract the provider's own wait hint from a rate-limit error.

    Groq's 429 body says exactly how long to wait ("Please try again in 8.5s").
    Honouring that is far better than blind exponential backoff: the token
    bucket refills on a fixed schedule, so sleeping the stated interval turns a
    hard failure into a short pause.
    """
    match = _RETRY_AFTER.search(str(exc))
    if not match:
        return None
    value = float(match.group(1))
    if (match.group(2) or "s").lower() == "ms":
        value /= 1000.0
    return min(value + 0.5, 30.0)


def _is_transient(exc: BaseException) -> bool:
    """Classify an exception as retryable (rate limit, timeout, 5xx, network)."""
    text = f"{type(exc).__name__}: {exc}".lower()
    markers = (
        "rate limit",
        "ratelimit",
        "429",
        "timeout",
        "timed out",
        "temporarily",
        "503",
        "502",
        "500",
        "overloaded",
        "connection",
        "unavailable",
    )
    return any(m in text for m in markers)


class LLMRouter:
    """Routes a prompt through primary -> fallback -> offline tiers.

    The router owns cost accounting for a single run so the budget cap can be
    enforced before a call is made rather than discovered afterwards.
    """

    def __init__(self, *, run_budget_usd: float | None = None) -> None:
        self.settings = get_settings()
        self.run_budget_usd = (
            run_budget_usd
            if run_budget_usd is not None
            else self.settings.budget_usd_per_run
        )
        self.spent_usd = 0.0
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.fallback_used = False
        self._clients: dict[str, Any] = {}

    # -- client construction -------------------------------------------------

    def _client(self, model: str):
        """Lazily build (and cache) a ChatGroq client for a model."""
        if model in self._clients:
            return self._clients[model]
        from langchain_groq import ChatGroq

        client = ChatGroq(
            model=model,
            api_key=self.settings.groq_api_key,
            temperature=0,  # deterministic sampling: reliability mitigation
            timeout=self.settings.llm_timeout_seconds,
            max_retries=0,  # retries are handled here so they are observable
        )
        self._clients[model] = client
        return client

    # -- single-tier call ----------------------------------------------------

    def _call_model(self, model: str, messages: Sequence[dict[str, str]]) -> LLMResult:
        """One attempt against one model. Raises on failure."""
        if self.settings.simulate_llm_failure and model == self.settings.groq_primary_model:
            # Fault injection: makes the fallback path demonstrable on demand.
            raise _TransientLLMError(
                "SIMULATE_LLM_FAILURE=1: primary model returned 503 Service Unavailable"
            )

        started = time.perf_counter()
        client = self._client(model)
        lc_messages = [(m["role"], m["content"]) for m in messages]
        response = client.invoke(lc_messages)
        latency_ms = (time.perf_counter() - started) * 1000

        usage = getattr(response, "usage_metadata", None) or {}
        p_tokens = int(usage.get("input_tokens", 0))
        c_tokens = int(usage.get("output_tokens", 0))
        content = response.content if isinstance(response.content, str) else str(response.content)

        return LLMResult(
            content=content,
            model=model,
            tier="",  # set by caller
            prompt_tokens=p_tokens,
            completion_tokens=c_tokens,
            cost_usd=estimate_cost(model, p_tokens, c_tokens),
            latency_ms=latency_ms,
        )

    def _call_with_retries(
        self, model: str, messages: Sequence[dict[str, str]], tier: str
    ) -> LLMResult:
        """Bounded retries with exponential backoff for one model tier."""
        errors: list[str] = []
        max_attempts = max(1, self.settings.llm_max_retries)

        for attempt in range(1, max_attempts + 1):
            try:
                result = self._call_model(model, messages)
                result.tier = tier
                result.attempts = attempt
                result.errors = errors
                return result
            except Exception as exc:  # noqa: BLE001 - classified below
                errors.append(f"{type(exc).__name__}: {exc}")
                retryable = isinstance(exc, _TransientLLMError) or _is_transient(exc)
                hinted = retry_after_seconds(exc)
                log.warning(
                    "llm_call_failed",
                    model=model,
                    tier=tier,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    retryable=retryable,
                    retry_after_s=hinted,
                    error=str(exc)[:300],
                )
                _record_failure(model, exc)
                if not retryable or attempt == max_attempts:
                    break
                # Prefer the provider's stated wait; fall back to exponential.
                delay = hinted if hinted is not None else min(2 ** (attempt - 1) * 0.5, 8.0)
                time.sleep(delay)

        raise _TransientLLMError(
            f"model {model} failed after {len(errors)} attempt(s): {errors[-1] if errors else 'unknown'}"
        )

    # -- public API ----------------------------------------------------------

    def invoke(
        self,
        messages: Sequence[dict[str, str]],
        *,
        purpose: str = "generic",
        offline_handler: Any = None,
    ) -> LLMResult:
        """Run a prompt through the degradation chain and account for its cost.

        ``offline_handler`` is a zero-argument callable returning a string; it is
        the deterministic tier-3 result used when no remote model can serve the
        request.
        """
        if self.spent_usd >= self.run_budget_usd:
            raise BudgetExceeded(
                f"run budget of ${self.run_budget_usd:.4f} exhausted (spent ${self.spent_usd:.4f})"
            )

        tiers: list[tuple[str, str]] = []
        if self.settings.llm_available:
            tiers.append((self.settings.groq_primary_model, "primary"))
            if self.settings.groq_fallback_model != self.settings.groq_primary_model:
                tiers.append((self.settings.groq_fallback_model, "fallback"))

        collected_errors: list[str] = []
        for model, tier in tiers:
            try:
                result = self._call_with_retries(model, messages, tier)
                # Carry the failures of the tiers we fell through, so a caller
                # inspecting the result can see *why* a lower tier served it
                # rather than having to correlate the logs.
                result.errors = collected_errors + result.errors
                self._account(result, purpose)
                return result
            except Exception as exc:  # noqa: BLE001
                collected_errors.append(str(exc))
                log.warning(
                    "llm_tier_exhausted", model=model, tier=tier, purpose=purpose,
                    error=str(exc)[:300],
                )

        # Tier 3: deterministic offline analyzer.
        if offline_handler is None:
            raise AllTiersFailed(
                f"no offline handler for purpose '{purpose}'; errors: {collected_errors}"
            )

        started = time.perf_counter()
        content = offline_handler()
        result = LLMResult(
            content=content,
            model="offline-deterministic",
            tier="offline",
            latency_ms=(time.perf_counter() - started) * 1000,
            errors=collected_errors,
        )
        log.info(
            "llm_offline_fallback",
            purpose=purpose,
            reason="no_api_key" if not self.settings.llm_available else "all_remote_tiers_failed",
            remote_errors=collected_errors[:3],
        )
        self._account(result, purpose)
        return result

    def invoke_structured(
        self,
        messages: Sequence[dict[str, str]],
        schema: type[T],
        *,
        purpose: str = "structured",
        offline_handler: Any = None,
        repair_attempts: int = 2,
        schema_hint: str | None = None,
    ) -> T:
        """Invoke and parse into a Pydantic model, repairing malformed JSON once.

        Structured output is an output guardrail in its own right: a response
        that will not validate against the schema never reaches the graph state.

        ``schema_hint`` overrides the generated JSON Schema with a hand-written
        shape. A full ``model_json_schema()`` dump of a nested model costs
        several hundred tokens on every call and every repair attempt, which
        matters under a per-minute token budget.
        """
        if schema_hint:
            instruction = (
                "Respond with a single JSON object only. No prose, no markdown fences.\n"
                f"Use exactly this shape:\n{schema_hint}"
            )
        else:
            schema_json = json.dumps(schema.model_json_schema(), indent=2)
            instruction = (
                "Respond with a single JSON object only. No prose, no markdown fences.\n"
                f"It must validate against this JSON Schema:\n{schema_json}"
            )
        convo = list(messages) + [{"role": "system", "content": instruction}]

        last_error = ""
        for attempt in range(1, repair_attempts + 2):
            result = self.invoke(convo, purpose=purpose, offline_handler=offline_handler)
            raw = _extract_json(result.content)
            try:
                return schema.model_validate_json(raw)
            except ValidationError as exc:
                last_error = str(exc)[:500]
                log.warning(
                    "structured_output_invalid",
                    purpose=purpose,
                    attempt=attempt,
                    error=last_error,
                )
                convo = list(messages) + [
                    {"role": "system", "content": instruction},
                    {"role": "assistant", "content": result.content[:2000]},
                    {
                        "role": "user",
                        "content": (
                            "That output failed schema validation with:\n"
                            f"{last_error}\nReturn corrected JSON only."
                        ),
                    },
                ]
        raise ValueError(f"could not obtain schema-valid output for '{purpose}': {last_error}")

    # -- accounting ----------------------------------------------------------

    def _account(self, result: LLMResult, purpose: str) -> None:
        self.calls += 1
        self.spent_usd += result.cost_usd
        self.prompt_tokens += result.prompt_tokens
        self.completion_tokens += result.completion_tokens
        if result.used_fallback:
            self.fallback_used = True

        _record_call(result)
        log.info(
            "llm_call",
            purpose=purpose,
            model=result.model,
            tier=result.tier,
            attempts=result.attempts,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            cost_usd=round(result.cost_usd, 6),
            run_spend_usd=round(self.spent_usd, 6),
            latency_ms=round(result.latency_ms, 1),
        )

        if self.spent_usd > self.run_budget_usd:
            raise BudgetExceeded(
                f"run budget ${self.run_budget_usd:.4f} exceeded after '{purpose}' "
                f"(spent ${self.spent_usd:.4f})"
            )


# --------------------------------------------------------------------------
# Metrics hooks (implemented in observability.metrics; imported lazily so this
# module stays importable on its own).
# --------------------------------------------------------------------------


def _record_call(result: LLMResult) -> None:
    try:
        from contract_audit.observability import metrics

        metrics.record_llm_call(
            model=result.model,
            tier=result.tier,
            cost_usd=result.cost_usd,
            latency_ms=result.latency_ms,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
        )
    except Exception:  # pragma: no cover - metrics must never break a run
        pass


def _record_failure(model: str, exc: BaseException) -> None:
    try:
        from contract_audit.observability import metrics

        metrics.record_llm_failure(model=model, reason=type(exc).__name__)
    except Exception:  # pragma: no cover
        pass


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _extract_json(text: str) -> str:
    """Pull the first JSON object out of a model response, fences or not."""
    text = text.strip()
    fenced = _FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text
