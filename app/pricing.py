from typing import Any

MODEL_PRICING_INR_PER_1M: dict[str, dict[str, float]] = {
    # Groq models (INR per 1M tokens)
    "llama-3.3-70b-versatile": {"input": 50.0, "output": 67.0},
    "llama-3.1-8b-instant": {"input": 4.25, "output": 6.80},
    "mixtral-8x7b-32768": {"input": 20.4, "output": 20.4},
    "gemma2-9b-it": {"input": 17.0, "output": 17.0},
    # Gemini models (INR per 1M tokens)
    "gemini-3.1-flash-lite": {"input": 8.5, "output": 34.0},
    "gemini-2.5-flash": {"input": 12.75, "output": 51.0},
    "gemini-2.5-flash-lite": {"input": 8.5, "output": 34.0},
    "gemini-2.5-pro": {"input": 106.25, "output": 850.0},
}

DEFAULT_PRICING_INR_PER_1M: dict[str, float] = {
    "input": 50.0,
    "output": 100.0,
}


def calculate_cost_inr(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> float:
    """Compute request cost in INR from model token rates."""
    pricing = MODEL_PRICING_INR_PER_1M.get(model, DEFAULT_PRICING_INR_PER_1M)
    input_cost = (max(prompt_tokens, 0) / 1_000_000) * pricing["input"]
    output_cost = (max(completion_tokens, 0) / 1_000_000) * pricing["output"]
    return round(input_cost + output_cost, 6)


def estimate_reserve_inr(
    messages: list[dict[str, Any]],
    model: str | None = None,
) -> float:
    """Estimate an upfront INR budget reservation from input character length."""
    total_chars = sum(len(str(msg.get("content") or "")) for msg in messages)
    est_prompt_tokens = max(1, total_chars // 4)
    est_cost = calculate_cost_inr(
        model or "llama-3.3-70b-versatile",
        est_prompt_tokens,
        256,
    )
    return round(max(0.05, est_cost), 6)
