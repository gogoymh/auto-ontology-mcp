#!/usr/bin/env bash
# Every `uses: owner/repo@ref` in ci.yml and release.yml must run on node24 (or be a
# composite/docker action): GitHub warns "Node.js 20 is deprecated" for node20 actions.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
refs="$(grep -hoE 'uses: *[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+' \
  "$root/.github/workflows/ci.yml" "$root/.github/workflows/release.yml" | sed 's/uses: *//' | sort -u)"
[ -n "$refs" ] || { echo "check_action_runtimes: no actions found" >&2; exit 1; }
bad=0
for ref in $refs; do
  repo="${ref%@*}" tag="${ref#*@}"
  using="$(gh api "repos/$repo/contents/action.yml?ref=$tag" --jq .content | base64 -d \
    | awk '/^runs:/ { r = 1; next } r && /^[^ ]/ { r = 0 } r && /using:/ { gsub(/["'\'' \r]/, "", $2); print $2; exit }')"
  echo "check_action_runtimes: $ref runs on ${using:-?}" >&2
  case "$using" in node24|composite|docker) ;; *) bad=1 ;; esac
done
exit "$bad"
