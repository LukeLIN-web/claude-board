#!/bin/bash
# Claude Fleet launcher. First run will create the venv and install deps.
set -e
cd "$(dirname "$0")"

# .env.local, then .env.local.<hostname>; sets PORT and VENV.
source scripts/env.sh

if [ ! -x "$VENV/bin/python" ]; then
    echo "[claude-fleet] creating venv at $VENV..."
    mkdir -p "$(dirname "$VENV")"
    python3 -m venv "$VENV"
fi

source "$VENV/bin/activate"

if ! python -c "import fastapi" 2>/dev/null; then
    echo "[claude-fleet] installing deps..."
    pip install -q -e .
fi

case "${1:-start}" in
start | restart) echo "[claude-fleet] board at http://127.0.0.1:${PORT}" ;;
esac

# Foreground mode belongs to the calling terminal: unsupervised, so Ctrl-C stops it.
if [ -n "$CLAUDE_FLEET_FOREGROUND" ]; then
    exec_board
fi

exec scripts/board-supervisor.sh "${1:-start}"
