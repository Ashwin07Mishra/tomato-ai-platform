CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS teams (
  id              serial PRIMARY KEY,
  name            text UNIQUE NOT NULL,
  policy          text NOT NULL DEFAULT 'cheapest' CHECK (policy IN ('cheapest','fastest','best_quality')),
  allowed_models  text[],                                  -- NULL = every enabled model
  rpm             int,                                     -- default per-key requests/minute, NULL = unlimited
  budget_inr      numeric(14,4),                           -- monthly, NULL = unlimited
  budget_tokens   bigint,                                  -- monthly, NULL = unlimited
  blocked_topics  text[] NOT NULL DEFAULT '{}',
  cache_enabled   boolean NOT NULL DEFAULT true,
  cache_threshold real NOT NULL DEFAULT 0.92,
  cache_ttl_s     int NOT NULL DEFAULT 3600,
  pii_restore     boolean NOT NULL DEFAULT true,           -- put original PII back into the response to the (trusted) caller
  shadow_model    text,
  shadow_pct      real NOT NULL DEFAULT 0,
  created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_keys (
  id          serial PRIMARY KEY,
  team_id     int NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  name        text NOT NULL DEFAULT 'default',
  prefix      text NOT NULL,
  key_hash    text UNIQUE NOT NULL,                        -- sha256; the raw key is shown once
  rpm         int,                                         -- overrides teams.rpm
  revoked     boolean NOT NULL DEFAULT false,
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- A route is a named model alias a team can call ("model": "support-chat").
CREATE TABLE IF NOT EXISTS routes (
  id        serial PRIMARY KEY,
  team_id   int NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  name      text NOT NULL,
  policy    text NOT NULL DEFAULT 'cheapest' CHECK (policy IN ('cheapest','fastest','best_quality')),
  models    text[],                                        -- candidate pool, NULL = all allowed
  variants  jsonb,                                         -- A/B: [{"model": "...", "weight": 50}, ...]
  UNIQUE (team_id, name)
);

CREATE TABLE IF NOT EXISTS prompts (
  id          serial PRIMARY KEY,
  team_id     int NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  name        text NOT NULL,
  description text NOT NULL DEFAULT '',
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (team_id, name)
);

CREATE TABLE IF NOT EXISTS prompt_versions (
  id         serial PRIMARY KEY,
  prompt_id  int NOT NULL REFERENCES prompts(id) ON DELETE CASCADE,
  version    int NOT NULL,
  messages   jsonb NOT NULL,                               -- [{"role": "...", "content": "... {{var}} ..."}]
  variables  text[] NOT NULL DEFAULT '{}',
  params     jsonb NOT NULL DEFAULT '{}',                  -- temperature, response_format, ...
  note       text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (prompt_id, version)
);

CREATE TABLE IF NOT EXISTS prompt_labels (
  prompt_id  int NOT NULL REFERENCES prompts(id) ON DELETE CASCADE,
  label      text NOT NULL,                                -- production, staging
  version    int NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (prompt_id, label)
);

CREATE TABLE IF NOT EXISTS datasets (
  id         serial PRIMARY KEY,
  team_id    int NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  name       text NOT NULL,
  scorer     text NOT NULL DEFAULT 'exact',                -- exact | contains | json_field:<key> | judge
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (team_id, name)
);

CREATE TABLE IF NOT EXISTS dataset_items (
  id         serial PRIMARY KEY,
  dataset_id int NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  variables  jsonb NOT NULL,
  expected   text NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_runs (
  id          serial PRIMARY KEY,
  prompt_id   int NOT NULL REFERENCES prompts(id) ON DELETE CASCADE,
  dataset_id  int NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  versions    int[] NOT NULL,
  models      text[] NOT NULL,
  status      text NOT NULL DEFAULT 'queued',              -- queued | running | done | failed
  error       text,
  created_at  timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);

ALTER TABLE eval_runs ADD COLUMN IF NOT EXISTS heartbeat timestamptz;  -- a running run with a stale heartbeat is resumed by any runner

CREATE TABLE IF NOT EXISTS eval_results (
  id                bigserial PRIMARY KEY,
  run_id            int NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
  item_id           int NOT NULL,
  version           int NOT NULL,
  model             text NOT NULL,
  output            text,
  score             real,
  latency_ms        real,
  cost_inr          numeric(14,6),
  prompt_tokens     int,
  completion_tokens int,
  error             text
);

CREATE TABLE IF NOT EXISTS cache_entries (
  id         bigserial PRIMARY KEY,
  team_id    int NOT NULL,
  scope      text NOT NULL,                                -- hash of everything except the last user turn
  guard      text NOT NULL,                                -- numbers + negations of the last user turn, must match exactly
  prompt     text NOT NULL,                                -- redacted last user turn (debugging)
  embedding  vector(384) NOT NULL,
  response   jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);
-- ponytail: exact scan inside (team, scope); add an HNSW index if one scope grows past ~50k rows.
CREATE INDEX IF NOT EXISTS cache_scope_idx ON cache_entries (team_id, scope, expires_at);

CREATE TABLE IF NOT EXISTS traces (
  id                uuid PRIMARY KEY,
  ts                timestamptz NOT NULL,
  team_id           int,
  key_id            int,
  session           text,
  route             text,                                  -- what the client asked for ("auto", a route, a model)
  provider          text,
  model             text,
  variant           text,
  stream            boolean,
  status            int NOT NULL,
  error             text,
  prompt_tokens     int NOT NULL DEFAULT 0,
  completion_tokens int NOT NULL DEFAULT 0,
  cost_inr          numeric(14,6) NOT NULL DEFAULT 0,
  latency_ms        real,
  ttft_ms           real,
  provider_ms       real,
  overhead_ms       real,                                  -- latency minus time spent waiting on providers
  cache_hit         boolean NOT NULL DEFAULT false,
  cache             text,                                  -- hit | miss | timeout (lookup over budget) | skip (ineligible) | off
  fallback          boolean NOT NULL DEFAULT false,
  attempts          jsonb,
  prompt_name       text,
  prompt_version    int,
  pii               jsonb,                                 -- counts of redacted entities, never the values
  schema_status     text,                                  -- valid | repaired | invalid
  request           jsonb,                                 -- redacted messages
  response          jsonb                                  -- redacted output
);
CREATE INDEX IF NOT EXISTS traces_ts_idx ON traces (ts);
CREATE INDEX IF NOT EXISTS traces_team_ts_idx ON traces (team_id, ts);
CREATE INDEX IF NOT EXISTS traces_session_idx ON traces (session) WHERE session IS NOT NULL;

CREATE TABLE IF NOT EXISTS shadow_results (
  id             bigserial PRIMARY KEY,
  ts             timestamptz NOT NULL DEFAULT now(),
  team_id        int NOT NULL,
  trace_id       uuid,
  primary_model  text,
  shadow_model   text,
  primary_output text,
  shadow_output  text,
  similarity     real,
  primary_ms     real,
  shadow_ms      real,
  primary_cost   numeric(14,6),
  shadow_cost    numeric(14,6),
  error          text
);

CREATE TABLE IF NOT EXISTS feedback (
  trace_id uuid PRIMARY KEY,
  score    real NOT NULL,                                  -- 1 = good, 0 = bad
  ts       timestamptz NOT NULL DEFAULT now()
);
