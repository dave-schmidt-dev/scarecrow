#!/bin/zsh
# Scarecrow launch contract: iTerm profile -> this script -> repo .venv Python.
# The speech daemon is mandatory; install it before launching with
# `make -C ../speech-stack install-daemon`.
# Keep this script, the dynamic profile, and README launch instructions aligned.
# Use this in the iTerm2 Scarecrow profile instead of calling .venv/bin/scarecrow directly.
SCRIPT_DIR="${0:A:h}"
REPO_ROOT="${SCRIPT_DIR:h}"
cd "$REPO_ROOT"
exec "$REPO_ROOT/.venv/bin/python" -m scarecrow "$@"
