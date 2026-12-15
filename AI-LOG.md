# AI Usage Log

## 1. Tools & Models Used
* **Gemini (architecture & debugging) + coding agent:** Used to plan the architecture, scaffold the FastAPI project (`app/main.py`, `app/db.py`, `app/auth.py`, `app/providers.py`, `app/pricing.py`), write the atomic PostgreSQL reservation query, and draft `scripts/verify.sh` and deployment configs.

---

## 2. Where the AI Was Wrong or Misleading (and How I Caught It)
1. **Deprecated Groq Model ID:** The AI defaulted the primary provider to `llama-3.3-70b-versatile`. When I ran my first live `curl` test against Groq's API, it returned `404 Not Found: The model does not exist or you do not have access to it` (Groq moved that model to Enterprise-only). I caught it immediately via live testing and switched to `openai/gpt-oss-20b`.
2. **Incomplete Fallback Trigger (`401` not caught):** When I simulated a primary provider failure by setting `PRIMARY_API_KEY=bad_key`, the gateway returned `401 Unauthorized` straight to the client instead of falling back to Gemini—because the AI's fallback condition only checked timeouts, `429`, and `5xx`. I updated `app/providers.py` to also fall back on `401`/`403` so a bad or expired primary key degrades gracefully.
3. **Supabase IPv6 Connection Timeout:** Using Supabase's direct connection string caused `psycopg2.OperationalError: timeout expired` crashes on IPv6. I traced the traceback in `uvicorn` logs and switched `DATABASE_URL` to Supabase's IPv4-compatible Session Pooler URI.

---

## 3. Where I Overrode the AI's Suggestion (and Why)
* **Database choice:** Instead of starting with a local SQLite file for speed, I chose **Supabase PostgreSQL** from the start so that virtual keys and usage logs persist across Render's ephemeral deployments and so I could implement real row-level atomic budget updates.
* **Plain SQL over ORM:** I kept `app/db.py` on plain `psycopg2` SQL queries rather than SQLAlchemy so I could inspect the exact `UPDATE ... RETURNING` concurrency query line by line.

---

## 4. How I Stayed in Control of Generated Code
* **Secrets & Config:** Manually verified `.gitignore` and `git status` before every commit to ensure `.env` and raw provider keys never entered the repo. Audited `app/auth.py` to confirm virtual keys are SHA-256 hashed before storage and raw keys are only returned once on creation.
* **Budget & Concurrency Logic:** Read and verified the exact SQL `UPDATE` and refund paths, then proved them empirically with live `curl` tests—including a tiny-budget `402` test, an over-budget `GET /usage` test, and two parallel `curl` requests racing on a ₹0.06 key.
* **Provider Calls:** Tested the happy path (Groq), single-provider failure (Groq → Gemini `gemini-3.1-flash-lite` fallback), and dual-provider failure (`502` + verified budget refund via `GET /usage`).

---

## 5. Something I Learned From Scratch This Weekend
* **Reserve-then-reconcile budgeting for LLMs:** Unlike standard APIs where cost is known upfront, LLM costs aren't known until the model finishes generating output tokens. I learned how to prevent concurrent overspending by atomically reserving a buffer in PostgreSQL before the upstream call, reconciling the exact delta afterward, and refunding on failure.
* **Supabase IPv4 Session Pooler vs. Direct IPv6 connections:** Learned why direct Supabase URIs fail on IPv4-only environments like Render's free tier and how to route through the Session Pooler instead.
