#!/usr/bin/env sh
set -eu

MAX_RETRIES=5
COUNT=1
until /app/.venv/bin/python manage.py migrate --noinput; do
    if [ "$COUNT" -ge "$MAX_RETRIES" ]; then
        echo "Database migration failed after ${MAX_RETRIES} attempts." >&2
        exit 1
    fi
    echo "Migration attempt ${COUNT}/${MAX_RETRIES} failed; retrying in 3s..." >&2
    COUNT=$((COUNT + 1))
    sleep 3
done

exec "$@"