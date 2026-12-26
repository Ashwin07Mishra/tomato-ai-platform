import os

e = os.environ.get

# Neon injects both; the pooled one (pgbouncer) breaks asyncpg's prepared statements and session advisory locks
DATABASE_URL = e("DATABASE_URL_UNPOOLED") or e("DATABASE_URL", "postgresql://tomato:tomato@127.0.0.1:5433/tomato")
REDIS_URL = e("REDIS_URL", "redis://127.0.0.1:6380/0")
EVAL_HOOKS = e("EVAL_HOOKS") == "1"          # enables /api/eval/* test hooks
MOCK_LLM_URL = e("MOCK_LLM_URL")             # enables the mock providers (tests / load test only)
USD_INR = float(e("USD_INR", "88"))
CONFIG_TTL = float(e("CONFIG_TTL", "10"))    # seconds; how fast admin changes (promotions, budgets) reach the gateway
ADMIN_USER = e("ADMIN_USER", "admin")
ADMIN_PASSWORD = e("ADMIN_PASSWORD", "admin")
DEV_SECRET = "dev-secret-change-me"
SECRET_KEY = e("SECRET_KEY") or DEV_SECRET
GATEWAY_URL = e("GATEWAY_URL", "http://127.0.0.1:8000")
EMBED_MODEL = e("EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2")  # 6 layers: ~2x faster than bge-small, see README
