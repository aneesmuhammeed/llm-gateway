from dataclasses import dataclass
import logging
import time
from typing import Any
from fastapi import HTTPException, status
import httpx

from app.config import redact_secrets, settings

logger = logging.getLogger(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"

DEFAULT_PRIMARY_MODEL = "openai/gpt-oss-20b"
DEFAULT_FALLBACK_MODEL = "gemini-3.1-flash-lite"
REQUEST_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class ProviderResult:
    """Normalized result returned by an upstream LLM provider call."""

    data: dict[str, Any]
    provider: str
    model: str
    fallback_used: bool
    latency_ms: int


class _RetryableProviderError(Exception):
    """Raised when the primary provider fails with a fallback-eligible error."""


def _resolve_fallback_model(requested_model: str | None) -> str:
    """Select a Gemini model when falling back from a non-Gemini model."""
    if requested_model and requested_model.startswith("gemini-"):
        return requested_model
    return DEFAULT_FALLBACK_MODEL


def _build_payload(
    model: str,
    messages: list[dict[str, Any]],
    temperature: float | None,
    max_tokens: int | None,
) -> dict[str, Any]:
    """Build an OpenAI-compatible non-streaming chat completion payload."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    return payload


def _extract_error_detail(response: httpx.Response) -> str:
    """Extract a concise error message from an upstream HTTP error response."""
    try:
        body = response.json()
        if isinstance(body, list) and body:
            body = body[0]
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict) and error.get("message"):
                return redact_secrets(str(error["message"]))
            if body.get("detail"):
                return redact_secrets(str(body["detail"]))
    except ValueError:
        pass
    return f"Upstream HTTP {response.status_code}"


async def _post_completion(
    client: httpx.AsyncClient,
    url: str,
    api_key: str,
    payload: dict[str, Any],
    *,
    allow_fallback_on_error: bool,
) -> dict[str, Any]:
    """Send a chat completion request and map transient failures for fallback."""
    if not api_key:
        if allow_fallback_on_error:
            raise _RetryableProviderError("Primary API key is not configured.")
        logger.warning("Gemini fallback failed: FALLBACK_API_KEY is not configured.")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Both primary (Groq) and fallback (Gemini) providers failed.",
        )

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        response = await client.post(url, json=payload, headers=headers)
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        safe_err = redact_secrets(str(exc)) or type(exc).__name__
        if allow_fallback_on_error:
            raise _RetryableProviderError(safe_err) from exc
        logger.warning("Gemini fallback failed with network/timeout error: %s", safe_err)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Both primary (Groq) and fallback (Gemini) providers failed.",
        ) from exc

    if response.status_code == 200:
        return response.json()

    # Trigger fallback on auth errors, rate limits, or upstream server errors
    is_retryable_status = (
        response.status_code in (401, 403, 429) or response.status_code >= 500
    )
    if allow_fallback_on_error:
        if is_retryable_status:
            raise _RetryableProviderError(
                f"Groq returned HTTP {response.status_code}"
            )
        raise HTTPException(
            status_code=response.status_code,
            detail=_extract_error_detail(response),
        )

    logger.warning(
        "Gemini fallback failed with HTTP %s: %s",
        response.status_code,
        _extract_error_detail(response),
    )
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Both primary (Groq) and fallback (Gemini) providers failed.",
    )


async def call_chat_completion(
    messages: list[dict[str, Any]],
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    stream: bool = False,
) -> ProviderResult:
    """Call Groq first and automatically fall back once to Gemini on transient errors."""
    if stream:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Streaming is not supported; set stream=false.",
        )

    primary_model = model or DEFAULT_PRIMARY_MODEL
    start = time.perf_counter()

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
        primary_payload = _build_payload(
            primary_model, messages, temperature, max_tokens
        )
        try:
            data = await _post_completion(
                client,
                GROQ_URL,
                settings.primary_api_key,
                primary_payload,
                allow_fallback_on_error=True,
            )
            latency_ms = int((time.perf_counter() - start) * 1000)
            return ProviderResult(
                data=data,
                provider="groq",
                model=primary_model,
                fallback_used=False,
                latency_ms=latency_ms,
            )
        except _RetryableProviderError as exc:
            logger.warning("Groq failed (%s); falling back to Gemini.", exc)

        fallback_model = _resolve_fallback_model(model)
        fallback_payload = _build_payload(
            fallback_model, messages, temperature, max_tokens
        )
        data = await _post_completion(
            client,
            GEMINI_URL,
            settings.fallback_api_key,
            fallback_payload,
            allow_fallback_on_error=False,
        )
        latency_ms = int((time.perf_counter() - start) * 1000)
        return ProviderResult(
            data=data,
            provider="gemini",
            model=fallback_model,
            fallback_used=True,
            latency_ms=latency_ms,
        )
