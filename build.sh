#!/usr/bin/env bash
set -o errexit

# Ensure uv is available on Render build environment
if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi

# Allow uv to download Python 3.15 if Render doesn't pre-install it
export UV_PYTHON_DOWNLOADS=automatic
uv python install 3.15

uv sync --frozen

# Use direct Neon URL for migrations when provided, otherwise DATABASE_URL
if [ -n "${MIGRATION_DATABASE_URL:-}" ]; then
    DATABASE_URL="$MIGRATION_DATABASE_URL" uv run python manage.py migrate --noinput
else
    uv run python manage.py migrate --noinput
fi
