#!/usr/bin/env bash
# Every `uses: owner/repo@ref` in .github/workflows/*.yml must run on node24 (or be a
# composite/docker action): GitHub warns "Node.js 20 is deprecated" for node20 actions.
# CI runs it in the lint job with GH_TOKEN, so a pull request that adds a node20 action fails.
# Usage: check_action_runtimes.sh [workflow-dir]   (default: the repo's .github/workflows)
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dir="${1:-$root/.github/workflows}"
refs="$(cat "$dir"/*.yml "$dir"/*.yaml 2>/dev/null \
  | grep -oE 'uses: *[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[A-Za-z0-9_.-]+' | sed 's/uses: *//' | sort -u || true)"
[ -n "$refs" ] || { echo "check_action_runtimes: no actions found in $dir" >&2; exit 1; }
bad=0
for ref in $refs; do
  path="${ref%@*}" tag="${ref#*@}"
  repo="$(echo "$path" | cut -d/ -f1-2)" sub="$(echo "$path" | cut -d/ -f3- -s)"
  meta=""
  for name in action.yml action.yaml; do
    meta="$(gh api "repos/$repo/contents/${sub:+$sub/}$name?ref=$tag" --jq .content 2>/dev/null)" && break
    meta=""
  done
  if [ -z "$meta" ]; then
    echo "check_action_runtimes: $ref has no action.yml (gh api failed; is GH_TOKEN set?)" >&2
    bad=1; continue
  fi
  using="$(printf '%s' "$meta" | base64 -d \
    | awk '/^runs:/ { r = 1; next } r && /^[^ ]/ { r = 0 } r && /using:/ { gsub(/["'\'' \r]/, "", $2); print $2; exit }')"
  echo "check_action_runtimes: $ref runs on ${using:-?}" >&2
  case "$using" in node24|composite|docker) ;; *) bad=1 ;; esac
done
[ "$bad" = 0 ] || echo "check_action_runtimes: FAIL - move the actions above to a node24 release" >&2
exit "$bad"
