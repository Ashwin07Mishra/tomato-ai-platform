"""Per-key RPM (sliding window) and per-team monthly ₹/token budgets, checked in one Redis round trip."""
import calendar
import math
import time
import uuid
from datetime import datetime, timezone

from . import db

MICRO = 1_000_000  # spend is stored in micro-rupees so INCRBY stays integer

# returns {code, value}: 0 ok, 1 rpm exceeded (value = oldest ts ms), 2 ₹ budget exceeded, 3 token budget exceeded
ADMIT = """
local spend = tonumber(redis.call('GET', KEYS[2]) or '0')
if tonumber(ARGV[4]) >= 0 and spend >= tonumber(ARGV[4]) then return {2, spend} end
local tok = tonumber(redis.call('GET', KEYS[3]) or '0')
if tonumber(ARGV[5]) >= 0 and tok >= tonumber(ARGV[5]) then return {3, tok} end
local rpm = tonumber(ARGV[3])
if rpm >= 0 then
  local now, window = tonumber(ARGV[1]), tonumber(ARGV[2])
  redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, now - window)
  if redis.call('ZCARD', KEYS[1]) >= rpm then
    local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    return {1, tonumber(oldest[2])}
  end
  redis.call('ZADD', KEYS[1], now, ARGV[6])
  redis.call('PEXPIRE', KEYS[1], window)
end
return {0, 0}
"""
_admit = None


def month() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m")


def seconds_to_month_end() -> int:
    now = datetime.now(timezone.utc)
    last = calendar.monthrange(now.year, now.month)[1]
    end = now.replace(day=last, hour=23, minute=59, second=59)
    return max(1, int((end - now).total_seconds()))


class Limited(Exception):
    def __init__(self, code: str, message: str, retry_after: int, headers: dict):
        super().__init__(message)
        self.code, self.message, self.retry_after, self.headers = code, message, retry_after, headers


async def admit(ctx: dict):
    global _admit
    if _admit is None:
        _admit = db.redis.register_script(ADMIT)
    team, rpm = ctx["team"], ctx["rpm"]
    m = month()
    now = int(time.time() * 1000)
    budget = int(team["budget_inr"] * MICRO) if team["budget_inr"] is not None else -1
    btok = team["budget_tokens"] if team["budget_tokens"] is not None else -1
    code, value = await _admit(
        keys=[f"rl:{ctx['key_id']}", f"spend:{team['id']}:{m}", f"tok:{team['id']}:{m}"],
        args=[now, 60_000, rpm if rpm is not None else -1, budget, btok, f"{now}-{uuid.uuid4().hex[:8]}"])
    if code == 1:
        retry = max(1, math.ceil((int(value) + 60_000 - now) / 1000))
        raise Limited("rate_limit_exceeded", f"Rate limit reached: {rpm} requests per minute for this API key.", retry,
                      {"x-ratelimit-limit-requests": str(rpm), "x-ratelimit-remaining-requests": "0",
                       "x-ratelimit-reset-requests": f"{retry}s"})
    if code == 2:
        raise Limited("budget_exceeded",
                      f"Monthly budget exhausted for team '{team['name']}': spent ₹{int(value) / MICRO:.4f} of ₹{team['budget_inr']:.4f}.",
                      seconds_to_month_end(), {})
    if code == 3:
        raise Limited("token_budget_exceeded",
                      f"Monthly token budget exhausted for team '{team['name']}': {value} of {team['budget_tokens']} tokens.",
                      seconds_to_month_end(), {})


async def charge(team_id: int, cost_inr: float, tokens: int):
    m = month()
    p = db.redis.pipeline(transaction=False)
    p.incrby(f"spend:{team_id}:{m}", round(cost_inr * MICRO))
    p.incrby(f"tok:{team_id}:{m}", tokens)
    p.expire(f"spend:{team_id}:{m}", 40 * 86400)
    p.expire(f"tok:{team_id}:{m}", 40 * 86400)
    await p.execute()


async def usage(team_id: int) -> dict:
    m = month()
    spend, tok = await db.redis.mget(f"spend:{team_id}:{m}", f"tok:{team_id}:{m}")
    return {"spend_inr": int(spend or 0) / MICRO, "tokens": int(tok or 0)}
