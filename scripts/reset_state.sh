#!/usr/bin/env bash
set -euo pipefail

AUTO_YES=0
RESTART_WEB=1

for arg in "$@"; do
    case "$arg" in
        --yes|-y) AUTO_YES=1 ;;
        --no-restart) RESTART_WEB=0 ;;
        *)
            echo "Usage: $0 [--yes] [--no-restart]" >&2
            exit 1
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

if [ ! -f docker-compose.yml ]; then
    echo "Error: docker-compose.yml not found in $REPO_ROOT" >&2
    exit 1
fi

get_env_value() {
    local key="$1"
    local default_val="$2"
    if [ -f .env ]; then
        local val
        val="$(grep -E "^${key}=" .env | tail -n 1 | cut -d '=' -f 2- | tr -d '\r' || true)"
        if [ -n "$val" ]; then
            printf '%s' "$val"
            return
        fi
    fi
    printf '%s' "$default_val"
}

PG_DB="$(get_env_value POSTGRES_DB tomato_db)"
PG_USER="$(get_env_value POSTGRES_USER tomato)"
REDIS_URL="$(get_env_value REDIS_URL redis://redis:6379/0)"

REDIS_DB="0"
if [[ "$REDIS_URL" =~ /([0-9]+)(\?.*)?$ ]]; then
    REDIS_DB="${BASH_REMATCH[1]}"
fi

if [ "$AUTO_YES" -ne 1 ]; then
    echo "This will PERMANENTLY DELETE all rows in Tomato Live app tables"
    echo "(Postgres DB='$PG_DB') and FLUSHDB Redis DB index '$REDIS_DB'."
    echo "Migrations, containers, volumes, and TLS certs will NOT be touched."
    read -r -p "Continue? [y/N]: " reply
    case "$reply" in
        y|Y|yes|YES) ;;
        *) echo "Aborted."; exit 0 ;;
    esac
fi

if [ "$RESTART_WEB" -eq 1 ]; then
    echo "[1/4] Stopping web container to pause dispatch worker & clear SSE hub..."
    docker compose stop web
else
    echo "[1/4] Skipping web container stop (--no-restart)."
fi

echo "[2/4] Truncating PostgreSQL application tables (keeping django_migrations intact)..."
docker compose exec -T postgres psql -v ON_ERROR_STOP=1 -U "$PG_USER" -d "$PG_DB" <<'SQL'
TRUNCATE TABLE
    dispatch_jobs,
    dispatch_offers,
    payment_events,
    order_events,
    orders,
    riders,
    restaurants,
    customers,
    users
RESTART IDENTITY CASCADE;

SELECT table_name,
       (xpath('/row/cnt/text()',
              query_to_xml(format('SELECT count(*) AS cnt FROM %I.%I', table_schema, table_name), false, true, '')
       ))[1]::text::int AS row_count
FROM information_schema.tables
WHERE table_schema = 'public'
  AND table_name IN (
      'dispatch_jobs', 'dispatch_offers', 'payment_events',
      'order_events', 'orders', 'riders', 'restaurants',
      'customers', 'users', 'django_migrations'
  )
ORDER BY table_name;
SQL

echo "[3/4] Flushing Redis DB ${REDIS_DB}..."
docker compose exec -T redis redis-cli -n "$REDIS_DB" FLUSHDB
echo -n "Redis DBSIZE (db ${REDIS_DB}): "
docker compose exec -T redis redis-cli -n "$REDIS_DB" DBSIZE

if [ "$RESTART_WEB" -eq 1 ]; then
    echo "[4/4] Starting web container and waiting for /health..."
    docker compose start web
    for i in $(seq 1 30); do
        if docker compose exec -T web /app/.venv/bin/python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).read()" >/dev/null 2>&1; then
            echo "Reset complete! Server is healthy (200 OK)."
            exit 0
        fi
        sleep 1
    done
    echo "Warning: web did not pass /health within 30s. Check: docker compose logs web" >&2
    exit 1
else
    echo "[4/4] Reset complete (web was not restarted)."
fi