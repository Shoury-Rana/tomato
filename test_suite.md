# Tomato Live — Test Suite Command Cheat Sheet

## 1. Mode 1: Local with `.env` *(e.g., local CPU + Neon + Upstash)*

> Skip `--run-django-tests` when `.env` points to remote Neon Free.

```powershell
# Low traffic (<50) — auto-starts uvicorn, reads DB/Redis invariants
uv run python scripts/test_suite.py --mode local-env --level low --start-server --check-db

# Low + real 30s expiry + 60s offline + SSE keepalive
uv run python scripts/test_suite.py --mode local-env --level low --start-server --include-expiry --include-offline --include-keepalive --check-db

# Moderate (100 riders / 300 orders / 120s — eval target)
uv run python scripts/test_suite.py --mode local-env --level moderate --start-server --seed-fallback-chunk 20 --check-db

# High (150 riders / 500 orders / 240s)
uv run python scripts/test_suite.py --mode local-env --level high --start-server --seed-fallback-chunk 20 --check-db

# Against an already-running local server (omit --start-server)
uv run python scripts/test_suite.py --mode local-env --level low --url http://127.0.0.1:8000 --check-db
```

---

## 2. Mode 2: Local with `.env.example` *(Local PostgreSQL + Local Redis)*

> `--start-server` automatically overrides only `ENABLE_EVAL_ENDPOINTS=true` inside the subprocess; all other `.env.example` values stay untouched.

```powershell
# Full verification (Django unit/concurrency tests + OpenAPI validate + functional + SSE + TTL checks + low load + DB/Redis audit)
uv run python scripts/test_suite.py --mode local-example --level low --start-server --run-django-tests --include-expiry --include-offline --include-keepalive --check-db

# Low traffic (quick sanity check)
uv run python scripts/test_suite.py --mode local-example --level low --start-server --check-db

# Moderate (100 riders / 300 orders / 120s — eval target)
uv run python scripts/test_suite.py --mode local-example --level moderate --start-server --check-db

# High (150 riders / 500 orders / 240s)
uv run python scripts/test_suite.py --mode local-example --level high --start-server --check-db

# Against an already-running local server (omit --start-server)
uv run python scripts/test_suite.py --mode local-example --level moderate --url http://127.0.0.1:8000 --check-db

# Verify EVAL_DISABLED (403) behavior without overriding flag
uv run python scripts/test_suite.py --mode local-example --level low --start-server --no-override-eval --skip-sse --skip-load
```

---

## 3. Mode 3: Deployed *(Render + Neon + Upstash)*

```powershell
# Quick smoke (low traffic, functional + SSE + 20-order load)
uv run python scripts/test_suite.py --mode deployed --level low

# Full functional + SSE + real 30s expiry + 60s offline + SSE keepalive + low load
uv run python scripts/test_suite.py --mode deployed --level low --include-expiry --include-offline --include-keepalive

# Moderate (100 riders / 300 orders / 120s — eval target)
uv run python scripts/test_suite.py --mode deployed --level moderate --seed-fallback-chunk 20

# Moderate — strict single-shot seeding check (no chunk fallback)
uv run python scripts/test_suite.py --mode deployed --level moderate

# High (150 riders / 500 orders / 240s)
uv run python scripts/test_suite.py --mode deployed --level high --seed-fallback-chunk 20

# High + sequential AI support probes during load
uv run python scripts/test_suite.py --mode deployed --level high --seed-fallback-chunk 20 --enable-llm-load 4

# Custom deployed URL or custom webhook secret
uv run python scripts/test_suite.py --mode deployed --level low --url https://your-service.onrender.com --webhook-secret whsec_aiopen_r2_test
```

---

## 4. Targeted Suite Runs *(Skip What You Don't Need)*

```powershell
# Functional core only (no SSE, no load)
uv run python scripts/test_suite.py --mode deployed --level low --skip-sse --skip-load

# SSE only (with keepalive check)
uv run python scripts/test_suite.py --mode deployed --level low --skip-functional --skip-load --include-keepalive

# Load benchmark only (skip functional & SSE)
uv run python scripts/test_suite.py --mode local-example --level moderate --start-server --skip-functional --skip-sse --check-db

# Only 30s expiry + 60s offline TTL checks
uv run python scripts/test_suite.py --mode deployed --level low --skip-functional --skip-sse --skip-load --include-expiry --include-offline
```

---

## 5. Custom Load Settings

```powershell
# Example: heavier capacity saturation test (capacity=1, 30 riders, 90 orders)
uv run python scripts/test_suite.py --mode local-example --level custom --start-server --riders 30 --restaurants 3 --customers 10 --orders 90 --rider-capacity 1 --concurrency 15 --ping-interval 5 --poll-interval 1 --sse-streams 3 --deadline 120 --check-db

# Example: custom deployed run with longer HTTP timeout & raw JSONL log
uv run python scripts/test_suite.py --mode deployed --level custom --riders 60 --restaurants 6 --customers 20 --orders 120 --concurrency 10 --sse-streams 4 --deadline 120 --ping-interval 5 --poll-interval 2 --http-timeout 45 --seed-fallback-chunk 20 --save-raw

# Example: custom port, custom env file, custom output folder
uv run python scripts/test_suite.py --mode local-env --level low --start-server --port 8010 --env-file .env.staging --out-dir test_results\staging

# Example: read-only DB/Redis audit with explicit DSNs (e.g., against Neon/Upstash after deployed run)
uv run python scripts/test_suite.py --mode deployed --level low --check-db --db-url "postgresql://..." --redis-url "rediss://..."
```

---

## 6. Compare Any Two Runs

```powershell
# Print comparison Markdown table to terminal
uv run python scripts/compare_reports.py test_results\<run_before>\report.json test_results\<run_after>\report.json

# Also save comparison to a Markdown file
uv run python scripts/compare_reports.py test_results\<run_before>\report.json test_results\<run_after>\report.json --out test_results\compare_latest.md
```

---

## 7. Built-In Baseline & Existing Project Commands

```powershell
# Django tests only (run against local PostgreSQL + Redis)
$env:DATABASE_URL="postgresql://postgres:admin@localhost:5432/tomato_db"
$env:REDIS_URL="redis://localhost:6379"
uv run python manage.py test -v 2

# OpenAPI schema validation
uv run python manage.py spectacular --validate --file NUL

# Original G2 simulator
uv run python scripts/simulate.py --url http://localhost:8000 --riders 100 --orders 200
```

---

## Quick Tips
- **Recommended 3-run baseline:** Run `local-example/low` (with `--run-django-tests`), `local-env/low`, and `deployed/low` first — then `moderate` on all three.
- **Files saved per run:** `test_results\<timestamp>_<mode>_<level>\report.md` and `report.json` (plus `server.log` when `--start-server` is used, and `raw_requests.jsonl` when `--save-raw` is passed).
- **Sharing results cheaply:** Copy/paste `report.md` (or the output of `compare_reports.py`). All JWTs, webhook signatures, and DB/Redis passwords are redacted automatically.


---
---
```
uv run python scripts/test_suite.py --mode local-example --level high --start-server --run-django-tests --ping-interval 5 --poll-interval 2 --sse-streams 10 --deadline 240 --http-timeout 45 --include-expiry --include-offline --include-keepalive --seed-fallback-chunk 20 --enable-llm-load 5 --check-db --save-raw; `
uv run python scripts/test_suite.py --mode local-env --level high --start-server --ping-interval 5 --poll-interval 2 --sse-streams 10 --deadline 240 --http-timeout 45 --include-expiry --include-offline --include-keepalive --seed-fallback-chunk 20 --enable-llm-load 5 --check-db --save-raw; `
uv run python scripts/test_suite.py --mode deployed --level high --url https://tomato-0i3x.onrender.com --ping-interval 5 --poll-interval 2 --sse-streams 10 --deadline 240 --http-timeout 45 --include-expiry --include-offline --include-keepalive --seed-fallback-chunk 20 --enable-llm-load 5 --save-raw --check-db --db-url "postgresql://neondb_owner:npg_znfmUXsO7pT0@ep-jolly-violet-brdg328r-pooler.c-6.ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require" --redis-url "rediss://default:gQAAAAAAAeBEAAIgcDIyY2YwZjE3YjA1MzI0ZTY0YjViYmQ5MmE5NzQwNjg3Yw@polite-koi-122948.upstash.io:6379"
```