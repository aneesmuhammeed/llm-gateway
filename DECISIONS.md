# Architectural Decisions — Minimal LLM Gateway

## 1. What I Built
I built a stateless HTTP LLM Gateway using **Python (FastAPI)** and **PostgreSQL (Supabase)** that sits between callers and upstream LLM providers (**Groq** as primary, **Google Gemini** as fallback). Callers authenticate using gateway-issued virtual keys (`gw_...`) instead of raw provider credentials, which stay strictly server-side. Every request is guarded by an atomic, concurrency-safe ₹ budget check, proxied with automatic provider fallback, and logged to PostgreSQL with token counts, latency, and estimated INR cost. The service is deployed to Render with all secrets injected via environment variables.

---

## 2. Moving Parts & Request Lifecycle

```text
Client (Virtual Key: gw_...)
   │
   ▼  POST /v1/chat/completions
[ FastAPI Gateway ]
   │
   ├─► 1. Enforce 256 KB body limit (413) & validate payload (reject stream=true with 400)
   ├─► 2. Auth: SHA-256 hash key → lookup in Supabase `api_keys` (401 if invalid/inactive)
   ├─► 3. Atomic Budget Reserve:
   │      UPDATE api_keys SET spent_inr = spent_inr + reserve
   │      WHERE id = ? AND is_active = true AND (spent_inr + reserve) <= budget_limit_inr
   │      (0 rows updated → 402 Payment Required)
   │
   ├─► 4. Provider Call (httpx, 10s timeout)
   │      ├─► Primary: Groq (openai/gpt-oss-20b)
   │      └─► On timeout / network error / 401 / 403 / 429 / 5xx:
   │            Fallback: Gemini (gemini-3.1-flash-lite via OpenAI-compatible endpoint)
   │      └─► If both fail: Refund `reserve` in DB → return 502 Bad Gateway
   │
   ├─► 5. Reconcile & Log (single DB transaction)
   │      ├─► Compute exact `cost_inr` from `prompt_tokens` & `completion_tokens`
   │      ├─► Adjust `spent_inr` by `(cost_inr - reserve)`
   │      └─► INSERT row into `usage_logs`
   │
   ▼
Client Response (LLM completion + `gateway_meta`: provider, fallback_used, cost_inr, latency_ms)
```

---

## 3. Admin Reporting, Guardrails & Offline Tests
* **Admin usage lookup (`GET /admin/keys/{key_id}/usage`):** Protected by `X-Admin-Secret`, returning `404` for unknown key IDs and the exact same 9-field JSON payload as `GET /usage` (`id`, `name`, `budget_limit_inr`, `spent_inr`, `remaining_inr`, `total_requests`, `total_prompt_tokens`, `total_completion_tokens`, `recent_logs`).
* **256 KB request size guardrail (`413`):** An ASGI `PayloadSizeLimitMiddleware` enforces a 256 KB ceiling on both `Content-Length` headers and chunked/streaming transfers before route execution.
* **Refund safety, rounding & secret redaction:** Post-reservation execution runs inside a `try...finally` block to guarantee `refund_budget` on any crash (including post-provider DB errors), INR amounts are rounded to 6 decimal places, and configured secrets are redacted from error details and logs.
* **Offline `pytest` suite (`tests/test_gateway.py`):** Exercises auth, budget enforcement, concurrent `0.06` INR race conditions, primary-to-Gemini fallback, crash-path refunds, `GET /usage` & `GET /admin/keys/{key_id}/usage`, `413` payload limits, and secret non-leakage without hitting live Supabase, Groq, or Gemini endpoints.
