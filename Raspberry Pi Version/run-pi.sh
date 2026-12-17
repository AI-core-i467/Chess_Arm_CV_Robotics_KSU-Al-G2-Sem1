#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

if [[ ! -x .venv/bin/python ]]; then
  printf 'Pi environment not found. Run ./install-pi.sh first.\n' >&2
  exit 1
fi

exec .venv/bin/python -X faulthandler -u pi_web.py
