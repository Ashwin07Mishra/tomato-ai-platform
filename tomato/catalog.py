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
    "anthropic": dict(kind="anthropic", base="https://api.anthropic.com/v1", key_env="ANTHROPIC_API_KEY"),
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


MODELS = [
    Model("gpt-4o-mini", "openai", "gpt-4o-mini", 0.15, 0.60, 7, "small", 900, json_schema=True),
    Model("gpt-4.1-mini", "openai", "gpt-4.1-mini", 0.40, 1.60, 8, "large", 1200, json_schema=True),
    Model("llama-3.1-8b-instant", "groq", "llama-3.1-8b-instant", 0.05, 0.08, 5, "small", 300),
    Model("llama-3.3-70b-versatile", "groq", "llama-3.3-70b-versatile", 0.59, 0.79, 8, "large", 600),
    Model("gemini-2.5-flash-lite", "gemini", "gemini-2.5-flash-lite", 0.10, 0.40, 6, "small", 700),
    Model("gemini-2.5-flash", "gemini", "gemini-2.5-flash", 0.30, 2.50, 8, "large", 1500),
    Model("claude-haiku", "anthropic", "claude-haiku-4-5", 1.00, 5.00, 8, "large", 1000),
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
