# LLM Gateway (FastAPI)

Minimal OpenAI-compatible LLM Gateway backed by PostgreSQL (`psycopg2`), virtual API keys with INR budget enforcement, Groq primary + Gemini fallback routing, and usage reporting.

## Required Environment Variables

Copy `.env.example` to `.env` and fill in your values:

- `DATABASE_URL` — PostgreSQL connection URI (e.g. `postgresql://postgres:password@localhost:5432/llm_gateway`)
- `PRIMARY_API_KEY` — Groq API key
- `FALLBACK_API_KEY` — Gemini API key
- `ADMIN_SECRET` — Secret required in `X-Admin-Secret` for `POST /admin/keys` and `GET /admin/keys/{key_id}/usage`

Requests larger than **256 KB** (via `Content-Length` or chunked transfer) are rejected with HTTP `413`.

## Run Locally

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload
```

On startup, the app automatically creates the `api_keys` and `usage_logs` tables if they do not exist.

## Quick Verification (`curl`)

```bash
# 1. Health check
curl http://localhost:8000/health

# 2. Create a virtual API key (save the returned `api_key`)
curl -X POST http://localhost:8000/admin/keys \
  -H "X-Admin-Secret: $ADMIN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"name":"demo-key","budget_limit_inr":10.0}'

# 3. Call chat completions
curl -X POST http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer <VIRTUAL_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Say hello in one sentence."}]}'

# 4. Check spend & recent logs (virtual key)
curl -H "Authorization: Bearer <VIRTUAL_KEY>" http://localhost:8000/usage

# 5. Check spend & recent logs by key ID (admin)
curl -H "X-Admin-Secret: $ADMIN_SECRET" http://localhost:8000/admin/keys/1/usage
```

Or run the automated verification script:

```bash
BASE_URL=http://localhost:8000 ADMIN_SECRET=your_admin_secret bash scripts/verify.sh
```

## Run Tests (`pytest`)

Install dev dependencies and run the offline test suite (uses an in-memory thread-safe store and mocked `httpx` responses—no live database or provider keys required):

```bash
pip install -r requirements-dev.txt
pytest -v
```

## Deploy (Docker / Render / Railway)

- **Docker**:
  ```bash
  docker build -t llm-gateway .
  docker run -p 8000:8000 --env-file .env llm-gateway
  ```
- **Render**: Use the included `render.yaml` Blueprint (`runtime: docker`, `plan: free`, `healthCheckPath: /health`) and set `DATABASE_URL`, `PRIMARY_API_KEY`, `FALLBACK_API_KEY`, and `ADMIN_SECRET` in the Render dashboard.
- **Railway**: Deploy directly from the `Dockerfile`; Railway automatically injects `PORT` and builds the image.
