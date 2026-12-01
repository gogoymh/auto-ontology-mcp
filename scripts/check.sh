#!/usr/bin/env bash
# Lint the whole repo with ruff, the same check CI runs (ci.yml "lint" job).
# Missions merge locally without GitHub CI, so the git hooks in .githooks call this
# before every commit and merge. Extra arguments go to ruff, e.g. --fix.
# RUFF overrides the ruff command (tests point it at a known binary).
#
# Ruff is picked fastest first. A worktree without .venv (such as a tool's merge
# worktree) must not fall to 'uv run', which syncs every dependency on first use:
#   1. $RUFF
#   2. this checkout's .venv/bin/ruff
#   3. the shared (main) checkout's .venv/bin/ruff
#   4. uvx ruff@<version pinned in uv.lock> (cached after the first download)
#   5. uv run ruff
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"

# Main checkout of this repo, or empty when this is not a linked git worktree.
shared_checkout() {
  local common
  common="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || return 0
  [ "$(basename "$common")" = ".git" ] || return 0
  common="$(dirname "$common")"
  [ "$common" != "$root" ] && echo "$common"
  return 0
}

# Ruff version uv.lock pins, or empty.
locked_ruff() {
  [ -f uv.lock ] || return 0
  awk '/^name = "ruff"$/ { hit = 1; next }
       hit && /^version = / { gsub(/"/, "", $3); print $3; exit }
       /^\[\[package\]\]/ { hit = 0 }' uv.lock
}

shared="$(shared_checkout)"
if [ -n "${RUFF:-}" ]; then
  ruff=("$RUFF")
elif [ -x .venv/bin/ruff ]; then
  ruff=(.venv/bin/ruff)
elif [ -n "$shared" ] && [ -x "$shared/.venv/bin/ruff" ]; then
  ruff=("$shared/.venv/bin/ruff")
elif command -v uvx >/dev/null 2>&1 && version="$(locked_ruff)" && [ -n "$version" ]; then
  ruff=(uvx "ruff@$version")
elif command -v uv >/dev/null 2>&1; then
  ruff=(uv run ruff)
else
  echo "check.sh: no ruff found (run 'uv sync' first)" >&2
  exit 1
fi
echo "check.sh: ${ruff[*]} check $*" >&2
"${ruff[@]}" check "$@"
