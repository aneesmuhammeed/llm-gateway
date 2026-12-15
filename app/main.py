from contextlib import asynccontextmanager
from datetime import datetime
import logging
from pathlib import Path
from typing import Any
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

from app.auth import (
    authenticate_virtual_key,
    generate_virtual_key,
    verify_admin_secret,
    verify_virtual_key,
)
from app.config import redact_secrets
from app.db import (
    check_db_connectivity,
    create_api_key,
    get_usage_report,
    init_db,
    record_usage_and_reconcile_spend,
    refund_budget,
    reserve_budget,
)
from app.pricing import calculate_cost_inr, estimate_reserve_inr
from app.providers import call_chat_completion

logger = logging.getLogger(__name__)
INDEX_HTML_PATH = Path(__file__).resolve().parent / "static" / "index.html"
MAX_REQUEST_BODY_BYTES = 256 * 1024  # 256 KB


class PayloadSizeLimitMiddleware:
    """Reject HTTP requests larger than max_bytes (both Content-Length and chunked)."""

    def __init__(self, asgi_app: Any, max_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        self.asgi_app = asgi_app
        self.max_bytes = max_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.asgi_app(scope, receive, send)
            return

        for header_name, header_value in scope.get("headers", []):
            if header_name.lower() == b"content-length":
                try:
                    content_length = int(header_value)
                except ValueError:
                    content_length = 0
                if content_length > self.max_bytes:
                    response = JSONResponse(
                        status_code=413,
                        content={"detail": "Request payload too large (max 256 KB)."},
                    )
                    await response(scope, receive, send)
                    return

        bytes_received = 0
        exceeded = False
        response_started = False

        async def limited_receive() -> dict[str, Any]:
            nonlocal bytes_received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                bytes_received += len(message.get("body", b""))
                if bytes_received > self.max_bytes:
                    exceeded = True
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        async def tracked_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if exceeded and not response_started:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        await self.asgi_app(scope, limited_receive, tracked_send)
        if exceeded and not response_started:
            response = JSONResponse(
                status_code=413,
                content={"detail": "Request payload too large (max 256 KB)."},
            )
            await response(scope, receive, send)


class CreateKeyRequest(BaseModel):
    """Request payload for creating a new virtual API key."""

    name: str = Field(..., min_length=1, max_length=120)
    budget_limit_inr: float = Field(..., gt=0)

    @field_validator("name")
    @classmethod
    def strip_non_empty_name(cls, value: str) -> str:
        """Trim surrounding whitespace and reject blank names."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank.")
        return cleaned


class CreateKeyResponse(BaseModel):
    """Response returned once when a new virtual API key is created."""

    id: int
    name: str
    api_key: str
    budget_limit_inr: float
    spent_inr: float
    is_active: bool
    created_at: datetime


class ChatCompletionRequest(BaseModel):
    """OpenAI-compatible non-streaming chat completion request payload."""

    messages: list[dict[str, Any]] = Field(..., min_length=1)
    model: str | None = None
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize database tables on application startup."""
    init_db()
    yield


app = FastAPI(
    title="LLM Gateway",
    version="0.1.0",
    lifespan=lifespan,
)
app.add_middleware(PayloadSizeLimitMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES)


@app.get("/", include_in_schema=False)
def ui_index() -> FileResponse:
    """Serve the minimal single-file HTML gateway test console."""
    return FileResponse(INDEX_HTML_PATH, media_type="text/html")


@app.get("/health")
def health_check() -> JSONResponse:
    """Check application and PostgreSQL database connectivity."""
    try:
        is_connected = check_db_connectivity()
    except Exception as exc:
        logger.warning("Database health check failed: %s", redact_secrets(str(exc)))
        is_connected = False

    if not is_connected:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "error", "database": "disconnected"},
        )

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"status": "ok", "database": "connected"},
    )


@app.post(
    "/admin/keys",
    response_model=CreateKeyResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_admin_secret)],
)
def create_virtual_key(payload: CreateKeyRequest) -> CreateKeyResponse:
    """Generate a new virtual API key, store its SHA-256 hash, and return the raw key once."""
    raw_key, key_hash = generate_virtual_key()
    record = create_api_key(
        key_hash=key_hash,
        name=payload.name,
        budget_limit_inr=payload.budget_limit_inr,
    )
    return CreateKeyResponse(
        id=record["id"],
        name=record["name"],
        api_key=raw_key,
        budget_limit_inr=record["budget_limit_inr"],
        spent_inr=record["spent_inr"],
        is_active=record["is_active"],
        created_at=record["created_at"],
    )


def _fetch_usage_or_404(key_id: int) -> dict[str, Any]:
    """Return a key's usage report or raise 404 if the key ID does not exist."""
    report = get_usage_report(key_id)
    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found.",
        )
    return report


@app.get(
    "/admin/keys/{key_id}/usage",
    dependencies=[Depends(verify_admin_secret)],
)
def get_admin_key_usage(key_id: int) -> dict[str, Any]:
    """Return usage and spend report for any key ID (protected by X-Admin-Secret)."""
    return _fetch_usage_or_404(key_id)


@app.get("/usage")
def get_usage(
    api_key: dict[str, Any] = Depends(authenticate_virtual_key),
) -> dict[str, Any]:
    """Return spend, token totals, and recent logs without blocking over-budget keys."""
    return _fetch_usage_or_404(api_key["id"])


@app.post("/v1/chat/completions")
async def chat_completions(
    payload: ChatCompletionRequest,
    api_key: dict[str, Any] = Depends(verify_virtual_key),
) -> dict[str, Any]:
    """Proxy chat completions to Groq with Gemini fallback using reserve-then-reconcile."""
    if payload.stream:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Streaming is not supported; set stream=false.",
        )

    reserve_inr = estimate_reserve_inr(payload.messages, payload.model)
    if not reserve_budget(api_key["id"], reserve_inr):
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="Budget limit exceeded for this API key.",
        )

    reconciled = False
    try:
        result = await call_chat_completion(
            messages=payload.messages,
            model=payload.model,
            temperature=payload.temperature,
            max_tokens=payload.max_tokens,
            stream=payload.stream,
        )

        usage = result.data.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        cost_inr = round(
            calculate_cost_inr(result.model, prompt_tokens, completion_tokens), 6
        )

        record_usage_and_reconcile_spend(
            key_id=api_key["id"],
            model=result.model,
            provider=result.provider,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_inr=cost_inr,
            reserve_inr=reserve_inr,
            latency_ms=result.latency_ms,
            status="success",
        )
        reconciled = True
    finally:
        if not reconciled:
            try:
                refund_budget(api_key["id"], reserve_inr)
            except Exception as refund_exc:
                logger.error(
                    "Failed to refund reserved budget for key_id=%s: %s",
                    api_key["id"],
                    redact_secrets(str(refund_exc)) or type(refund_exc).__name__,
                )

    response_body = dict(result.data)
    response_body["gateway_meta"] = {
        "provider": result.provider,
        "fallback_used": result.fallback_used,
        "cost_inr": cost_inr,
        "latency_ms": result.latency_ms,
    }
    return response_body
