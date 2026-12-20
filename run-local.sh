#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
export SCHEDULER_DATA_DIR="${SCHEDULER_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/718-scheduler}"
if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
fi
if ! .venv/bin/python -c 'import web_app' 2>/dev/null; then
    .venv/bin/python -m pip install -r requirements.txt
fi
if [ ! -e "$SCHEDULER_DATA_DIR/users.json" ]; then
    .venv/bin/python seed_data.py
fi
printf '자료 위치 %s\n' "$SCHEDULER_DATA_DIR"
exec .venv/bin/python -m uvicorn web_app:app --host 127.0.0.1 --port 8000
