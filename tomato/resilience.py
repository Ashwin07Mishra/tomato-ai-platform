"""Routing policies, retries with backoff, fallback, and per-provider circuit breakers."""
import asyncio
import random
import time
from collections import deque
from dataclasses import dataclass, field

from . import catalog
from .catalog import Model
from .providers import ProviderError

RETRIES = 1                # extra attempts on the same provider for 429/5xx
BACKOFF_BASE = 0.1         # seconds, doubled per retry, plus jitter
MAX_RETRY_AFTER = 2.0      # a longer Retry-After means "go elsewhere" rather than wait
TTFT_TIMEOUT = 20.0        # seconds to first token before we fail over


class Breaker:
    """closed -> open after 5 consecutive failures, or >=50% failures over >=10 calls in the last 60s.
    open -> half-open after the cooldown (30s, doubling on each re-open, max 300s).
    half-open lets exactly one probe through: success closes, failure re-opens.

    ponytail: state is per gateway process, so each replica learns an outage on its own (5 failed calls).
    Move the state to Redis if replicas multiply and those calls matter."""

    FAILS_TO_OPEN, WINDOW_S, MIN_CALLS, RATE = 5, 60.0, 10, 0.5
    BASE_COOLDOWN, MAX_COOLDOWN = 30.0, 300.0

    def __init__(self):
        self.state = "closed"
        self.consecutive = 0
        self.calls: deque = deque()     # (ts, ok)
        self.cooldown = self.BASE_COOLDOWN
        self.open_until = 0.0
        self.probe_out = False

    def allow(self) -> bool:
        if self.state == "closed":
            return True
        if self.state == "open" and time.monotonic() >= self.open_until:
            self.state, self.probe_out = "half_open", False
        if self.state == "half_open" and not self.probe_out:
            self.probe_out = True
            return True
        return False

    def _record(self, ok: bool):
        now = time.monotonic()
        self.calls.append((now, ok))
        while self.calls and self.calls[0][0] < now - self.WINDOW_S:
            self.calls.popleft()

    def success(self):
        self._record(True)
        self.consecutive = 0
        if self.state != "closed":
            self.state, self.cooldown, self.calls = "closed", self.BASE_COOLDOWN, deque()

    def failure(self):
        self._record(False)
        self.consecutive += 1
        if self.state == "half_open":
            self.cooldown = min(self.cooldown * 2, self.MAX_COOLDOWN)
            self._open()
        elif self.state == "closed":
            fails = sum(1 for _, ok in self.calls if not ok)
            if self.consecutive >= self.FAILS_TO_OPEN or (len(self.calls) >= self.MIN_CALLS and fails / len(self.calls) >= self.RATE):
                self._open()

    def _open(self):
        self.state, self.open_until, self.probe_out = "open", time.monotonic() + self.cooldown, False

    def snapshot(self) -> dict:
        return {"state": self.state, "consecutive_failures": self.consecutive,
                "open_for_s": round(max(0.0, self.open_until - time.monotonic()), 1) if self.state == "open" else 0,
                "cooldown_s": self.cooldown}


breakers: dict[str, Breaker] = {}


def breaker(provider: str) -> Breaker:
    return breakers.setdefault(provider, Breaker())


# Observed time-to-first-token per model (EWMA), feeds the "fastest" policy.
latency_ewma: dict[str, float] = {}


def observe_latency(model: Model, ms: float):
    prev = latency_ewma.get(model.id, model.latency_ms)
    latency_ewma[model.id] = 0.8 * prev + 0.2 * ms


def _sort_key(policy: str):
    if policy == "fastest":
        return lambda m: latency_ewma.get(m.id, m.latency_ms)
    if policy == "best_quality":
        return lambda m: (-m.quality, m.usd_in + m.usd_out)
    return lambda m: (m.usd_in + 3 * m.usd_out)  # cheapest: output tokens dominate a chat bill


def candidates(team: dict, routes: dict, requested: str, needs_tools: bool) -> tuple[list[Model], str, str | None]:
    """Returns (ordered candidates, policy used, A/B variant)."""
    pool = catalog.enabled_models()
    if team.get("allowed_models"):
        pool = [m for m in pool if m.id in team["allowed_models"]]
    if needs_tools:
        pool = [m for m in pool if m.tools]
    variant = None

    if requested in routes:                               # a named route: its own policy and pool
        route = routes[requested]
        policy = route["policy"]
        if route.get("models"):
            pool = [m for m in pool if m.id in route["models"]]
        ordered = sorted(pool, key=_sort_key(policy))
        if route.get("variants"):                          # A/B: weighted pick goes first, the rest stay as fallback
            vs = [v for v in route["variants"] if any(m.id == v["model"] for m in ordered)]
            if vs:
                variant = random.choices([v["model"] for v in vs], weights=[v.get("weight", 1) for v in vs])[0]
                ordered.sort(key=lambda m: m.id != variant)
        return ordered, policy, variant

    policy = team.get("policy") or "cheapest"
    pinned = catalog.find(requested)
    if pinned and pinned in pool:                          # known model: try it first, then its tier, then the rest
        rest = sorted((m for m in pool if m is not pinned), key=_sort_key(policy))
        rest.sort(key=lambda m: m.tier != pinned.tier)
        return [pinned] + rest, "pinned", None
    return sorted(pool, key=_sort_key(policy)), policy, None   # unknown name ("auto"): team policy


def parse_chaos(header: str | None) -> set[str]:
    """X-Tomato-Chaos: fail-provider=groq[,gemini]"""
    out = set()
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k.strip() == "fail-provider":
            out |= {p.strip() for p in v.split(",") if p.strip()}
    return out


@dataclass
class CallResult:
    model: Model
    value: object
    attempts: list = field(default_factory=list)
    provider_ms: float = 0.0

    @property
    def fallback(self) -> bool:
        return any(a["model"] != self.model.id for a in self.attempts)


class AllFailed(Exception):
    def __init__(self, attempts, last: ProviderError | None):
        super().__init__("all providers failed")
        self.attempts, self.last = attempts, last


async def call_with_fallback(cands: list[Model], fn, chaos: set[str], no_fallback: bool = False) -> CallResult:
    """fn(model) -> awaitable result. Tries candidates in order; retries 429/5xx with backoff; skips open breakers.
    If every attempt failed and some candidates were skipped only because their breaker was open,
    try those as a last resort: the breaker must never turn a possible success into a failure."""
    attempts, skipped, last = [], [], None
    provider_ms = 0.0
    if no_fallback:
        cands = cands[:1]

    async def try_model(m: Model):
        nonlocal last, provider_ms
        br = breaker(m.provider)
        for i in range(RETRIES + 1):
            t = time.perf_counter()
            try:
                if m.provider in chaos:
                    raise ProviderError(503, f"chaos: {m.provider} marked failing", chaos=True)
                value = await fn(m)
                provider_ms += (time.perf_counter() - t) * 1000
                br.success()
                return value
            except ProviderError as e:
                provider_ms += (time.perf_counter() - t) * 1000
                attempts.append({"provider": m.provider, "model": m.id, "status": e.status, "error": e.message[:160]})
                if not e.fallback_ok:
                    raise                                   # caller's error, surface it as-is
                br.failure()
                last = e
                if not e.retry_same or i == RETRIES or (e.retry_after or 0) > MAX_RETRY_AFTER:
                    return None
                await asyncio.sleep(max(e.retry_after or 0, BACKOFF_BASE * 2 ** i) + random.uniform(0, 0.05))
        return None

    for m in cands:
        if not breaker(m.provider).allow():
            attempts.append({"provider": m.provider, "model": m.id, "status": None, "error": "circuit open"})
            skipped.append(m)
            continue
        value = await try_model(m)
        if value is not None:
            return CallResult(m, value, attempts, provider_ms)

    for m in sorted(skipped, key=lambda m: breaker(m.provider).open_until):
        value = await try_model(m)
        if value is not None:
            return CallResult(m, value, attempts, provider_ms)
    raise AllFailed(attempts, last)
