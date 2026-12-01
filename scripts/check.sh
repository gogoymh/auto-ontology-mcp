#!/usr/bin/env bash
# Lint the whole repo with ruff, the same check CI runs (ci.yml "lint" job).
# Missions merge locally without GitHub CI, so the git hooks in .githooks call this
# before every commit and merge. Extra arguments go to ruff, e.g. --fix.
# RUFF overrides the ruff command (tests point it at a known binary).
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
if [ -n "${RUFF:-}" ]; then
  ruff=("$RUFF")
elif [ -x .venv/bin/ruff ]; then
  ruff=(.venv/bin/ruff)
elif command -v uv >/dev/null 2>&1; then
  ruff=(uv run ruff)
else
  echo "check.sh: no ruff found (run 'uv sync' first)" >&2
  exit 1
fi
echo "check.sh: ${ruff[*]} check $*" >&2
"${ruff[@]}" check "$@"
