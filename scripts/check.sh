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
#   3. the shared (main) checkout's .venv/bin/ruff, when its version matches uv.lock
#   4. uvx ruff@<version pinned in uv.lock> (cached after the first download)
# pyproject only says 'ruff>=0.14', so the shared .venv can drift from uv.lock and
# lint differently per worktree; a drifted shared ruff is used only without uvx.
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

# Version of a ruff binary ("ruff 0.17.6" -> 0.17.6), or empty.
ruff_version() {
  "$1" --version 2>/dev/null | awk '{ print $2; exit }'
}

shared="$(shared_checkout)"
locked="$(locked_ruff)"
shared_ruff=""
if [ -n "$shared" ] && [ -x "$shared/.venv/bin/ruff" ]; then
  shared_ruff="$shared/.venv/bin/ruff"
  if [ -n "$locked" ] && command -v uvx >/dev/null 2>&1; then
    have="$(ruff_version "$shared_ruff")"
    if [ "$have" != "$locked" ]; then
      echo "check.sh: shared ruff ${have:-unknown} != uv.lock $locked, using uvx" >&2
      shared_ruff=""
    fi
  elif [ -n "$locked" ]; then
    have="$(ruff_version "$shared_ruff")"
    [ "$have" = "$locked" ] ||
      echo "check.sh: shared ruff ${have:-unknown} != uv.lock $locked and no uvx; results may differ from CI" >&2
  fi
fi

if [ -n "${RUFF:-}" ]; then
  ruff=("$RUFF")
elif [ -x .venv/bin/ruff ]; then
  ruff=(.venv/bin/ruff)
elif [ -n "$shared_ruff" ]; then
  ruff=("$shared_ruff")
elif command -v uvx >/dev/null 2>&1 && [ -n "$locked" ]; then
  ruff=(uvx "ruff@$locked")
elif command -v uv >/dev/null 2>&1; then
  ruff=(uv run ruff)
else
  echo "check.sh: no ruff found (run 'uv sync' first)" >&2
  exit 1
fi
echo "check.sh: ${ruff[*]} check $*" >&2
"${ruff[@]}" check "$@"
