#!/usr/bin/env bash
# Local CI for this repo. Runs on this machine, not on a GitHub runner.
# Run it with `make ci` or scripts/ci.sh; the pre-push hook (if enabled) runs it too.
set -euo pipefail
cd "$(dirname "$0")/.."
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
step() { printf '\n== %s\n' "$*"; }
need() { command -v "$1" >/dev/null 2>&1 || { echo "missing tool: $1 ($2)" >&2; exit 1; }; }

need uv "brew install uv"
for py in 3.11 3.12 3.13 3.14 3.15; do
  step "python $py"
  rm -rf "$TMP/venv"; uv venv -q --python "$py" "$TMP/venv"
  export VIRTUAL_ENV="$TMP/venv" PATH="$TMP/venv/bin:$PATH"
  uv pip install -q -e ".[dev]"
  ruff check .
  ruff format --check .
  pytest -q
  aqa demo --out "$TMP/aqa-demo" && test -s "$TMP/aqa-demo/report.html" && test -s "$TMP/aqa-demo/proposals/PR.md"
done

printf "\nlocal CI passed\n"
