#!/bin/zsh
# Maintenance CLI launcher; recording is provided by the native macOS app.
# Derive the checkout from this script and forward maintenance arguments intact.
SCRIPT_DIR="${0:A:h}"
REPO_ROOT="${SCRIPT_DIR:h}"
cd "$REPO_ROOT"
exec "$REPO_ROOT/.venv/bin/python" -m scarecrow "$@"
