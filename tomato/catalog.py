"""Providers and models the gateway knows. A provider is enabled when its API key (or mock URL) is set."""
import os
from dataclasses import dataclass, field

from . import settings

PROVIDERS = {
    "openai": dict(kind="openai", base="https://api.openai.com/v1", key_env="OPENAI_API_KEY"),
    "groq": dict(kind="openai", base="https://api.groq.com/openai/v1", key_env="GROQ_API_KEY"),
    "gemini": dict(kind="openai", base="https://generativelanguage.googleapis.com/v1beta/openai", key_env="GEMINI_API_KEY",
                   drop={"user", "seed", "parallel_tool_calls", "presence_penalty", "frequency_penalty", "logprobs"}),
    "openrouter": dict(kind="openai", base="https://openrouter.ai/api/v1", key_env="OPENROUTER_API_KEY"),
    # Two names on the same fake upstream so fallback and chaos are testable offline.
    "mock": dict(kind="openai", base_env="MOCK_LLM_URL"),
    "mockalt": dict(kind="openai", base_env="MOCK_LLM_URL"),
}


@dataclass
class Model:
    id: str
    provider: str
    upstream: str
    usd_in: float           # per 1M tokens
    usd_out: float
    quality: int            # 1-10, our own ranking for the best_quality policy
    tier: str               # small | large; a pinned model falls back within its tier first
    latency_ms: float       # prior for the fastest policy, replaced by observed EWMA
    tools: bool = True
    json_schema: bool = False  # supports response_format json_schema natively
    extra: dict = field(default_factory=dict)

    @property
    def inr_in(self):
        return self.usd_in * settings.USD_INR

    @property
    def inr_out(self):
        return self.usd_out * settings.USD_INR

    def cost_inr(self, prompt_tokens: int, completion_tokens: int) -> float:
        return (prompt_tokens * self.inr_in + completion_tokens * self.inr_out) / 1e6


# Prices are USD per 1M tokens (input, output), list prices at the time of writing; edit here when they change.
# Model ids verified against each provider's /models and a tool-call + streamed-usage probe (2026-12-21).
MODELS = [
    Model("gpt-oss-20b", "groq", "openai/gpt-oss-20b", 0.075, 0.30, 6, "small", 500),
    Model("gpt-oss-120b", "groq", "openai/gpt-oss-120b", 0.15, 0.60, 8, "large", 700),
    Model("qwen3.8-27b", "groq", "qwen/qwen3.8-27b", 0.29, 0.59, 7, "large", 500),
    Model("gemini-3.5-flash-lite", "gemini", "gemini-3.5-flash-lite", 0.10, 0.40, 6, "small", 800),
    # quality 7, not 9: on the free tier it takes 20-45 s or 429s (measured 2026-12-27), so best_quality must not lead with it
    Model("gemini-3.5-flash", "gemini", "gemini-3.5-flash", 0.30, 2.50, 7, "large", 20000),
    Model("gpt-4o-mini", "openai", "gpt-4o-mini", 0.15, 0.60, 7, "small", 900, json_schema=True),
    Model("gpt-4.1-mini", "openai", "gpt-4.1-mini", 0.40, 1.60, 8, "large", 1200, json_schema=True),
    Model("mock-fast", "mock", "mock-fast", 0.01, 0.02, 3, "small", 100),
    Model("mock-smart", "mockalt", "mock-smart", 0.50, 1.00, 9, "large", 300),
]


def provider_enabled(name: str) -> bool:
    p = PROVIDERS[name]
    if "base_env" in p:
        return bool(settings.MOCK_LLM_URL)
    return bool(os.environ.get(p["key_env"]))


def provider_conf(name: str) -> dict:
    p = PROVIDERS[name]
    base = settings.MOCK_LLM_URL if "base_env" in p else p["base"]
    key = os.environ.get(p.get("key_env", ""), "mock")
    return {**p, "base": base.rstrip("/"), "key": key}


def enabled_models() -> list[Model]:
    return [m for m in MODELS if provider_enabled(m.provider)]


def enabled_providers() -> list[str]:
    return [p for p in PROVIDERS if provider_enabled(p)]


def find(name: str) -> Model | None:
    """Accepts "model-id" or "provider/model-id"."""
    for m in enabled_models():
        if name in (m.id, f"{m.provider}/{m.id}", m.upstream):
            return m
    return None
