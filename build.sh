#!/usr/bin/env bash
set -o errexit

# Ensure uv is available on Render build environment
if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi

# Store managed Python 3.15 inside the project dir so Render ships it to runtime
export PATH="$HOME/.local/bin:$PATH"
unset UV_NO_MANAGED_PYTHON
export UV_PYTHON_INSTALL_DIR="$PWD/.uv-python"
export UV_PYTHON_DOWNLOADS=automatic
export UV_PYTHON_PREFERENCE=only-managed
uv python install 3.15

uv sync --frozen --link-mode=copy

# Use direct Neon URL for migrations when provided, otherwise DATABASE_URL
if [ -n "${MIGRATION_DATABASE_URL:-}" ]; then
    DATABASE_URL="$MIGRATION_DATABASE_URL" uv run python manage.py migrate --noinput
else
    uv run python manage.py migrate --noinput
fi
