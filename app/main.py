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
        logger.warning("Database health check failed: %s", exc)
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


@app.get("/usage")
def get_usage(
    api_key: dict[str, Any] = Depends(authenticate_virtual_key),
) -> dict[str, Any]:
    """Return spend, token totals, and recent logs without blocking over-budget keys."""
    report = get_usage_report(api_key["id"])
    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found.",
        )
    return report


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

    try:
        result = await call_chat_completion(
            messages=payload.messages,
            model=payload.model,
            temperature=payload.temperature,
            max_tokens=payload.max_tokens,
            stream=payload.stream,
        )
    except Exception:
        refund_budget(api_key["id"], reserve_inr)
        raise

    usage = result.data.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    cost_inr = calculate_cost_inr(result.model, prompt_tokens, completion_tokens)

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

    response_body = dict(result.data)
    response_body["gateway_meta"] = {
        "provider": result.provider,
        "fallback_used": result.fallback_used,
        "cost_inr": cost_inr,
        "latency_ms": result.latency_ms,
    }
    return response_body
