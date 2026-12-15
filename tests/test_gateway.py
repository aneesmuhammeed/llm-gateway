from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import threading
import time
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
import pytest

from app import auth, config, main, providers


TEST_SECRETS = {
    "primary_api_key": "gsk_test_primary_secret_999",
    "fallback_api_key": "AIza_test_fallback_secret_888",
    "admin_secret": "adm_test_secret_777",
    "database_url": "postgresql://postgres:db_secret_pw_666@localhost:5432/llm_gateway",
}


class InMemoryGatewayStore:
    """Thread-safe in-memory store mimicking Postgres row locks for atomic budget ops."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._next_key_id = 1
        self._next_log_id = 1
        self._keys_by_id: dict[int, dict[str, Any]] = {}
        self._key_id_by_hash: dict[str, int] = {}
        self._logs: list[dict[str, Any]] = []

    def init_db(self) -> None:
        return None

    def check_db_connectivity(self) -> bool:
        return True

    def create_api_key(
        self, key_hash: str, name: str, budget_limit_inr: float
    ) -> dict[str, Any]:
        with self._lock:
            key_id = self._next_key_id
            self._next_key_id += 1
            record = {
                "id": key_id,
                "key_hash": key_hash,
                "name": name,
                "budget_limit_inr": round(float(budget_limit_inr), 6),
                "spent_inr": 0.0,
                "is_active": True,
                "created_at": datetime.now(timezone.utc),
            }
            self._keys_by_id[key_id] = record
            self._key_id_by_hash[key_hash] = key_id
            return self._public_key(record)

    def get_api_key_by_hash(self, key_hash: str) -> dict[str, Any] | None:
        with self._lock:
            key_id = self._key_id_by_hash.get(key_hash)
            if key_id is None:
                return None
            return self._public_key(self._keys_by_id[key_id])

    def set_key_state(
        self,
        key_id: int,
        *,
        spent_inr: float | None = None,
        is_active: bool | None = None,
    ) -> None:
        with self._lock:
            rec = self._keys_by_id[key_id]
            if spent_inr is not None:
                rec["spent_inr"] = round(float(spent_inr), 6)
            if is_active is not None:
                rec["is_active"] = is_active

    def get_key_raw(self, key_id: int) -> dict[str, Any]:
        with self._lock:
            return self._public_key(self._keys_by_id[key_id])

    def reserve_budget(self, key_id: int, reserve_inr: float) -> bool:
        with self._lock:
            rec = self._keys_by_id.get(key_id)
            if rec is None or not rec["is_active"]:
                return False
            if (rec["spent_inr"] + reserve_inr) > rec["budget_limit_inr"]:
                return False
            rec["spent_inr"] = round(rec["spent_inr"] + reserve_inr, 6)
            return True

    def refund_budget(self, key_id: int, reserve_inr: float) -> None:
        with self._lock:
            rec = self._keys_by_id.get(key_id)
            if rec is not None:
                rec["spent_inr"] = round(max(0.0, rec["spent_inr"] - reserve_inr), 6)

    def record_usage_and_reconcile_spend(
        self,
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
        with self._lock:
            clean_cost = round(float(cost_inr), 6)
            delta_inr = round(clean_cost - reserve_inr, 6)
            rec = self._keys_by_id[key_id]
            rec["spent_inr"] = round(max(0.0, rec["spent_inr"] + delta_inr), 6)
            log_id = self._next_log_id
            self._next_log_id += 1
            self._logs.append(
                {
                    "id": log_id,
                    "key_id": key_id,
                    "model": model,
                    "provider": provider,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cost_inr": clean_cost,
                    "latency_ms": latency_ms,
                    "status": status,
                    "created_at": datetime.now(timezone.utc),
                }
            )

    def get_usage_report(self, key_id: int) -> dict[str, Any] | None:
        with self._lock:
            rec = self._keys_by_id.get(key_id)
            if rec is None:
                return None
            key_logs = [log for log in self._logs if log["key_id"] == key_id]
            recent = sorted(
                key_logs, key=lambda item: (item["created_at"], item["id"]), reverse=True
            )[:10]
            spent = round(float(rec["spent_inr"]), 6)
            limit = round(float(rec["budget_limit_inr"]), 6)
            return {
                "id": key_id,
                "name": rec["name"],
                "budget_limit_inr": limit,
                "spent_inr": spent,
                "remaining_inr": round(max(limit - spent, 0.0), 6),
                "total_requests": len(key_logs),
                "total_prompt_tokens": sum(log["prompt_tokens"] for log in key_logs),
                "total_completion_tokens": sum(
                    log["completion_tokens"] for log in key_logs
                ),
                "recent_logs": [
                    {k: v for k, v in log.items() if k != "key_id"} for log in recent
                ],
            }

    @staticmethod
    def _public_key(record: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": record["id"],
            "name": record["name"],
            "budget_limit_inr": record["budget_limit_inr"],
            "spent_inr": record["spent_inr"],
            "is_active": record["is_active"],
            "created_at": record["created_at"],
        }


def _ok_completion(content: str = "ok", prompt_tokens: int = 10, completion_tokens: int = 5) -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
    }


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch):
    store = InMemoryGatewayStore()
    fake_settings = config.Settings(**TEST_SECRETS)

    monkeypatch.setattr(config, "settings", fake_settings)
    monkeypatch.setattr(auth, "settings", fake_settings)
    monkeypatch.setattr(providers, "settings", fake_settings)

    monkeypatch.setattr(main, "init_db", store.init_db)
    monkeypatch.setattr(main, "check_db_connectivity", store.check_db_connectivity)
    monkeypatch.setattr(main, "create_api_key", store.create_api_key)
    monkeypatch.setattr(main, "get_usage_report", store.get_usage_report)
    monkeypatch.setattr(main, "reserve_budget", store.reserve_budget)
    monkeypatch.setattr(main, "refund_budget", store.refund_budget)
    monkeypatch.setattr(
        main, "record_usage_and_reconcile_spend", store.record_usage_and_reconcile_spend
    )
    monkeypatch.setattr(auth, "get_api_key_by_hash", store.get_api_key_by_hash)

    provider_calls: list[dict[str, Any]] = []
    responder = {
        "fn": lambda url, json_body: httpx.Response(
            200, json=_ok_completion(), request=httpx.Request("POST", url)
        )
    }

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def post(self, url: str, json: dict[str, Any], headers: dict[str, str]) -> httpx.Response:
            provider_calls.append({"url": url, "json": json, "headers": headers})
            result = responder["fn"](url, json)
            if isinstance(result, Exception):
                raise result
            return result

    monkeypatch.setattr(providers.httpx, "AsyncClient", FakeAsyncClient)

    def set_responder(fn: Any) -> None:
        responder["fn"] = fn

    client = TestClient(main.app, raise_server_exceptions=False)
    return {
        "client": client,
        "store": store,
        "provider_calls": provider_calls,
        "set_responder": set_responder,
        "admin_headers": {"X-Admin-Secret": TEST_SECRETS["admin_secret"]},
    }


def _create_key(env: dict[str, Any], name: str = "test-key", budget: float = 10.0) -> dict[str, Any]:
    res = env["client"].post(
        "/admin/keys",
        headers=env["admin_headers"],
        json={"name": name, "budget_limit_inr": budget},
    )
    assert res.status_code == 201
    return res.json()


def test_auth_errors(env: dict[str, Any]) -> None:
    client = env["client"]
    payload = {"messages": [{"role": "user", "content": "hi"}]}

    # Missing, malformed, unknown virtual key
    assert client.post("/v1/chat/completions", json=payload).status_code == 401
    assert (
        client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Basic abc"},
            json=payload,
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer   "},
            json=payload,
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer gw_nonexistent_key"},
            json=payload,
        ).status_code
        == 401
    )

    # Inactive virtual key
    created = _create_key(env)
    env["store"].set_key_state(created["id"], is_active=False)
    assert (
        client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {created['api_key']}"},
            json=payload,
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/usage",
            headers={"Authorization": f"Bearer {created['api_key']}"},
        ).status_code
        == 401
    )

    # Admin endpoints reject missing/wrong X-Admin-Secret
    assert client.post("/admin/keys", json={"name": "k", "budget_limit_inr": 1}).status_code in (401, 403)
    assert (
        client.post(
            "/admin/keys",
            headers={"X-Admin-Secret": "wrong"},
            json={"name": "k", "budget_limit_inr": 1},
        ).status_code
        in (401, 403)
    )
    assert client.get(f"/admin/keys/{created['id']}/usage").status_code in (401, 403)
    assert (
        client.get(
            f"/admin/keys/{created['id']}/usage",
            headers={"X-Admin-Secret": "wrong"},
        ).status_code
        in (401, 403)
    )


def test_budget_enforcement_and_over_budget_usage(env: dict[str, Any]) -> None:
    client = env["client"]
    created = _create_key(env, budget=0.10)
    headers = {"Authorization": f"Bearer {created['api_key']}"}

    # spent (0.08) + reserve (0.05) > budget_limit (0.10) -> 402 with 0 provider calls
    env["store"].set_key_state(created["id"], spent_inr=0.08)
    res = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert res.status_code == 402
    assert len(env["provider_calls"]) == 0

    # Over-budget key can still check GET /usage
    env["store"].set_key_state(created["id"], spent_inr=0.12)
    usage_res = client.get("/usage", headers=headers)
    assert usage_res.status_code == 200
    assert usage_res.json()["spent_inr"] == 0.12
    assert usage_res.json()["remaining_inr"] == 0.0


def test_concurrency_race_on_near_exhausted_key(env: dict[str, Any]) -> None:
    client = env["client"]
    created = _create_key(env, name="race-key", budget=0.06)
    headers = {"Authorization": f"Bearer {created['api_key']}"}

    def slow_groq(url: str, json_body: dict[str, Any]) -> httpx.Response:
        time.sleep(0.05)
        return httpx.Response(
            200,
            json=_ok_completion(prompt_tokens=20, completion_tokens=10),
            request=httpx.Request("POST", url),
        )

    env["set_responder"](slow_groq)

    def fire() -> int:
        r = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
        return r.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(lambda _: fire(), range(2)))

    assert statuses == [200, 402]
    assert env["store"].get_key_raw(created["id"])["spent_inr"] <= 0.06
    assert len(env["provider_calls"]) == 1


@pytest.mark.parametrize(
    "groq_outcome",
    [
        429,
        500,
        401,
        "timeout",
    ],
)
def test_fallback_to_gemini_on_primary_failures(
    env: dict[str, Any], groq_outcome: int | str
) -> None:
    client = env["client"]
    created = _create_key(env, budget=5.0)
    headers = {"Authorization": f"Bearer {created['api_key']}"}

    def responder(url: str, json_body: dict[str, Any]) -> httpx.Response | Exception:
        if url == providers.GROQ_URL:
            if groq_outcome == "timeout":
                return httpx.ReadTimeout("timed out", request=httpx.Request("POST", url))
            return httpx.Response(
                int(groq_outcome),
                json={"error": {"message": f"groq {groq_outcome}"}},
                request=httpx.Request("POST", url),
            )
        return httpx.Response(
            200,
            json=_ok_completion("from gemini", prompt_tokens=15, completion_tokens=5),
            request=httpx.Request("POST", url),
        )

    env["set_responder"](responder)

    res = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["gateway_meta"]["provider"] == "gemini"
    assert body["gateway_meta"]["fallback_used"] is True
    assert len(env["provider_calls"]) == 2


def test_bad_client_payload_skips_providers_and_budget(env: dict[str, Any]) -> None:
    client = env["client"]
    created = _create_key(env, budget=5.0)
    headers = {"Authorization": f"Bearer {created['api_key']}"}

    r_stream = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
    )
    assert r_stream.status_code == 400

    r_empty = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"messages": []},
    )
    assert r_empty.status_code == 422

    r_missing = client.post("/v1/chat/completions", headers=headers, json={})
    assert r_missing.status_code == 422

    assert len(env["provider_calls"]) == 0
    assert env["store"].get_key_raw(created["id"])["spent_inr"] == 0.0


def test_both_providers_fail_returns_502_and_refunds_budget(env: dict[str, Any]) -> None:
    client = env["client"]
    created = _create_key(env, budget=5.0)
    env["store"].set_key_state(created["id"], spent_inr=1.25)
    headers = {"Authorization": f"Bearer {created['api_key']}"}

    def fail_both(url: str, json_body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            503,
            json={"error": {"message": "upstream down"}},
            request=httpx.Request("POST", url),
        )

    env["set_responder"](fail_both)

    res = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert res.status_code == 502
    assert env["store"].get_key_raw(created["id"])["spent_inr"] == 1.25


def test_unexpected_crash_after_reservation_refunds_budget(env: dict[str, Any]) -> None:
    client = env["client"]
    created = _create_key(env, budget=5.0)
    env["store"].set_key_state(created["id"], spent_inr=0.5)
    headers = {"Authorization": f"Bearer {created['api_key']}"}

    # Crash inside pricing layer after provider returns 200
    with patch.object(main, "calculate_cost_inr", side_effect=RuntimeError("pricing boom")):
        res = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
    assert res.status_code == 500
    assert env["store"].get_key_raw(created["id"])["spent_inr"] == 0.5

    # Crash inside provider layer
    with patch.object(main, "call_chat_completion", side_effect=RuntimeError("provider boom")):
        res2 = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
    assert res2.status_code == 500
    assert env["store"].get_key_raw(created["id"])["spent_inr"] == 0.5


def test_usage_endpoints_user_and_admin(env: dict[str, Any]) -> None:
    client = env["client"]
    created = _create_key(env, name="usage-key", budget=10.0)
    headers = {"Authorization": f"Bearer {created['api_key']}"}

    def responder(url: str, json_body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200,
            json=_ok_completion("hi", prompt_tokens=100, completion_tokens=50),
            request=httpx.Request("POST", url),
        )

    env["set_responder"](responder)

    r1 = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"messages": [{"role": "user", "content": "hello"}]},
    )
    assert r1.status_code == 200
    expected_cost = r1.json()["gateway_meta"]["cost_inr"]

    user_usage = client.get("/usage", headers=headers)
    admin_usage = client.get(
        f"/admin/keys/{created['id']}/usage", headers=env["admin_headers"]
    )
    assert user_usage.status_code == 200
    assert admin_usage.status_code == 200
    assert user_usage.json() == admin_usage.json()

    data = user_usage.json()
    assert data["id"] == created["id"]
    assert data["name"] == "usage-key"
    assert data["budget_limit_inr"] == 10.0
    assert data["spent_inr"] == expected_cost
    assert data["remaining_inr"] == round(10.0 - expected_cost, 6)
    assert data["total_requests"] == 1
    assert data["total_prompt_tokens"] == 100
    assert data["total_completion_tokens"] == 50
    assert len(data["recent_logs"]) == 1
    assert data["recent_logs"][0]["provider"] == "groq"
    assert data["recent_logs"][0]["cost_inr"] == expected_cost

    assert (
        client.get("/admin/keys/99999/usage", headers=env["admin_headers"]).status_code
        == 404
    )


def test_payload_limit_413_content_length_and_chunked(env: dict[str, Any]) -> None:
    client = env["client"]
    created = _create_key(env, budget=5.0)
    headers = {
        "Authorization": f"Bearer {created['api_key']}",
        "Content-Type": "application/json",
    }

    oversized_body = (
        b'{"messages":[{"role":"user","content":"' + (b"a" * (257 * 1024)) + b'"}]}'
    )

    # 1. With Content-Length header
    r_cl = client.post("/v1/chat/completions", headers=headers, content=oversized_body)
    assert r_cl.status_code == 413

    # 2. Chunked transfer (generator without Content-Length)
    def chunk_gen():
        chunk_size = 32 * 1024
        for i in range(0, len(oversized_body), chunk_size):
            yield oversized_body[i : i + chunk_size]

    r_chunked = client.post(
        "/v1/chat/completions", headers=headers, content=chunk_gen()
    )
    assert r_chunked.status_code == 413
    assert len(env["provider_calls"]) == 0


def test_no_secret_leaks_in_responses(env: dict[str, Any]) -> None:
    client = env["client"]
    created = _create_key(env, budget=5.0)
    headers = {"Authorization": f"Bearer {created['api_key']}"}
    responses: list[str] = []

    # Success
    responses.append(
        client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"messages": [{"role": "user", "content": "hi"}]},
        ).text
    )

    # 401 & 400 & 422
    responses.append(client.post("/v1/chat/completions", json={}).text)
    responses.append(
        client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
        ).text
    )

    # Upstream 400 echoing PRIMARY_API_KEY
    env["set_responder"](
        lambda url, json_body: httpx.Response(
            400,
            json={"error": {"message": f"Invalid key {TEST_SECRETS['primary_api_key']}"}},
            request=httpx.Request("POST", url),
        )
    )
    responses.append(
        client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"messages": [{"role": "user", "content": "hi"}]},
        ).text
    )

    # Upstream 502 where both echo secrets
    env["set_responder"](
        lambda url, json_body: httpx.Response(
            500,
            json={
                "error": {
                    "message": f"Err {TEST_SECRETS['primary_api_key']} {TEST_SECRETS['fallback_api_key']}"
                }
            },
            request=httpx.Request("POST", url),
        )
    )
    responses.append(
        client.post(
            "/v1/chat/completions",
            headers=headers,
            json={"messages": [{"role": "user", "content": "hi"}]},
        ).text
    )

    # /health error where DB error contains DATABASE_URL
    with patch.object(
        main,
        "check_db_connectivity",
        side_effect=RuntimeError(f"Failed DSN {TEST_SECRETS['database_url']}"),
    ):
        responses.append(client.get("/health").text)

    # 500 crash containing secrets
    with patch.object(
        main,
        "call_chat_completion",
        side_effect=RuntimeError(f"Crash {TEST_SECRETS['admin_secret']}"),
    ):
        responses.append(
            client.post(
                "/v1/chat/completions",
                headers=headers,
                json={"messages": [{"role": "user", "content": "hi"}]},
            ).text
        )

    sensitive_values = [
        TEST_SECRETS["primary_api_key"],
        TEST_SECRETS["fallback_api_key"],
        TEST_SECRETS["admin_secret"],
        TEST_SECRETS["database_url"],
        "db_secret_pw_666",
    ]
    combined = "\n".join(responses)
    for secret in sensitive_values:
        assert secret not in combined
