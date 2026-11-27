#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
PY="${PY:-/opt/homebrew/bin/python3.11}"
if [ ! -x "$PY" ]; then
  PY="$(command -v python3)"
fi
exec "$PY" server.py
