from contextlib import contextmanager
from typing import Any, Iterator
import psycopg2
from psycopg2.extensions import connection as PgConnection

from app.config import settings

CREATE_API_KEYS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS api_keys (
    id SERIAL PRIMARY KEY,
    key_hash TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    budget_limit_inr DOUBLE PRECISION NOT NULL,
    spent_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

CREATE_USAGE_LOGS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS usage_logs (
    id SERIAL PRIMARY KEY,
    key_id INTEGER NOT NULL REFERENCES api_keys(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


@contextmanager
def get_db_connection() -> Iterator[PgConnection]:
    """Yield a PostgreSQL connection, committing on success and closing on exit."""
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL environment variable is not set.")

    conn = psycopg2.connect(settings.database_url, connect_timeout=10)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create required database tables if they do not already exist."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(CREATE_API_KEYS_TABLE_SQL)
            cur.execute(CREATE_USAGE_LOGS_TABLE_SQL)


def check_db_connectivity() -> bool:
    """Verify PostgreSQL connectivity with a lightweight query."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1;")
            row = cur.fetchone()
            return row == (1,)


def _round_inr(value: float) -> float:
    """Round INR monetary amounts to 6 decimal places to avoid float drift."""
    return round(float(value), 6)


def _row_to_api_key(row: tuple[Any, ...]) -> dict[str, Any]:
    """Map an api_keys database row tuple to a dictionary."""
    return {
        "id": row[0],
        "name": row[1],
        "budget_limit_inr": _round_inr(row[2]),
        "spent_inr": _round_inr(row[3]),
        "is_active": row[4],
        "created_at": row[5],
    }


def create_api_key(key_hash: str, name: str, budget_limit_inr: float) -> dict[str, Any]:
    """Insert a new hashed virtual API key and return the created record."""
    query = """
        INSERT INTO api_keys (key_hash, name, budget_limit_inr)
        VALUES (%s, %s, %s)
        RETURNING id, name, budget_limit_inr, spent_inr, is_active, created_at;
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query, (key_hash, name, budget_limit_inr))
            row = cur.fetchone()
    return _row_to_api_key(row)


def get_api_key_by_hash(key_hash: str) -> dict[str, Any] | None:
    """Fetch a virtual API key record by its SHA-256 hash."""
    query = """
        SELECT id, name, budget_limit_inr, spent_inr, is_active, created_at
        FROM api_keys
        WHERE key_hash = %s;
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query, (key_hash,))
            row = cur.fetchone()
    if row is None:
        return None
    return _row_to_api_key(row)


def reserve_budget(key_id: int, reserve_inr: float) -> bool:
    """Atomically reserve budget before calling an upstream LLM provider.

    PostgreSQL acquires a row-level lock on the matched api_keys row during UPDATE,
    serializing concurrent requests so near-exhausted keys cannot overspend.
    """
    query = """
        UPDATE api_keys
        SET spent_inr = ROUND((spent_inr + %s)::NUMERIC, 6)::DOUBLE PRECISION
        WHERE id = %s
          AND is_active = true
          AND (spent_inr + %s) <= budget_limit_inr
        RETURNING id;
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query, (reserve_inr, key_id, reserve_inr))
            row = cur.fetchone()
    return row is not None


def refund_budget(key_id: int, reserve_inr: float) -> None:
    """Refund a prior budget reservation when upstream LLM calls fail."""
    query = """
        UPDATE api_keys
        SET spent_inr = ROUND(GREATEST(0.0, spent_inr - %s)::NUMERIC, 6)::DOUBLE PRECISION
        WHERE id = %s;
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query, (reserve_inr, key_id))


def record_usage_and_reconcile_spend(
    key_id: int,
    model: str,
    provider: str,
    prompt_tokens: int,
    completion_tokens: int,
    cost_inr: float,
    reserve_inr: float,
    latency_ms: int,
    status: str,
) -> None:
    """Insert a usage_logs row and reconcile spent_inr by (cost_inr - reserve_inr) in one transaction."""
    clean_cost = _round_inr(cost_inr)
    delta_inr = _round_inr(clean_cost - reserve_inr)
    insert_log_sql = """
        INSERT INTO usage_logs (
            key_id,
            model,
            provider,
            prompt_tokens,
            completion_tokens,
            cost_inr,
            latency_ms,
            status
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
    """
    # Adjust the pre-reserved spent_inr by the difference between actual and reserved cost.
    reconcile_spend_sql = """
        UPDATE api_keys
        SET spent_inr = ROUND(GREATEST(0.0, spent_inr + %s)::NUMERIC, 6)::DOUBLE PRECISION
        WHERE id = %s;
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                insert_log_sql,
                (
                    key_id,
                    model,
                    provider,
                    prompt_tokens,
                    completion_tokens,
                    clean_cost,
                    latency_ms,
                    status,
                ),
            )
            cur.execute(reconcile_spend_sql, (delta_inr, key_id))


def get_usage_report(key_id: int) -> dict[str, Any] | None:
    """Fetch key spend summary, aggregated token totals, and 10 most recent usage logs."""
    key_sql = """
        SELECT name, budget_limit_inr, spent_inr
        FROM api_keys
        WHERE id = %s;
    """
    totals_sql = """
        SELECT
            COUNT(*)::INTEGER,
            COALESCE(SUM(prompt_tokens), 0)::INTEGER,
            COALESCE(SUM(completion_tokens), 0)::INTEGER
        FROM usage_logs
        WHERE key_id = %s;
    """
    recent_sql = """
        SELECT
            id,
            model,
            provider,
            prompt_tokens,
            completion_tokens,
            cost_inr,
            latency_ms,
            status,
            created_at
        FROM usage_logs
        WHERE key_id = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 10;
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(key_sql, (key_id,))
            key_row = cur.fetchone()
            if key_row is None:
                return None

            cur.execute(totals_sql, (key_id,))
            totals_row = cur.fetchone()

            cur.execute(recent_sql, (key_id,))
            recent_rows = cur.fetchall()

    name, raw_budget_limit, raw_spent = key_row
    budget_limit_inr = _round_inr(raw_budget_limit)
    spent_inr = _round_inr(raw_spent)
    total_requests, total_prompt_tokens, total_completion_tokens = totals_row
    recent_logs = [
        {
            "id": row[0],
            "model": row[1],
            "provider": row[2],
            "prompt_tokens": row[3],
            "completion_tokens": row[4],
            "cost_inr": _round_inr(row[5]),
            "latency_ms": row[6],
            "status": row[7],
            "created_at": row[8],
        }
        for row in recent_rows
    ]
    return {
        "id": key_id,
        "name": name,
        "budget_limit_inr": budget_limit_inr,
        "spent_inr": spent_inr,
        "remaining_inr": _round_inr(max(budget_limit_inr - spent_inr, 0.0)),
        "total_requests": total_requests,
        "total_prompt_tokens": total_prompt_tokens,
        "total_completion_tokens": total_completion_tokens,
        "recent_logs": recent_logs,
    }
