#!/bin/sh
# Exit 1 while pull requests of preconquer-gogoymh pile up on GitHub (AOM-244, AOM-255).
# Its changes reach main through one sync pull request (scripts/pr_sync.sh), so any open ship PR or
# ship/ branch is a leftover of preconquer-to-main, empty or not, and a second sync PR is a bug.
set -eu
BR=preconquer-gogoymh
HEADS=$(gh pr list --state open --limit 200 --json number,headRefName --jq '.[] | "#\(.number) \(.headRefName)"')
SHIP_PRS=$(printf '%s\n' "$HEADS" | awk -v p="ship/$BR/" 'index($2, p) == 1 {print $1}')
SYNC_PRS=$(printf '%s\n' "$HEADS" | awk -v b="$BR" '$2 == b {print $1}')
SHIP_BRANCHES=$(git ls-remote --heads origin "ship/$BR/*" | awk '{print substr($2, 12)}')
bad=0
if [ -n "$SHIP_PRS" ]; then echo "FAIL: open ship PRs:" $SHIP_PRS; bad=1; fi
if [ -n "$SHIP_BRANCHES" ]; then echo "FAIL: ship branches left on origin:" $SHIP_BRANCHES; bad=1; fi
if [ "$(printf '%s' "$SYNC_PRS" | grep -c .)" -gt 1 ]; then echo "FAIL: more than one sync PR:" $SYNC_PRS; bad=1; fi
[ "$bad" -eq 0 ] || exit 1
echo "OK: no ship PR or ship branch is left; open sync PR: ${SYNC_PRS:-none}"
