#!/bin/sh
# Check the work branch for duplicate sync PRs and leftover ship refs (AOM-244, AOM-255).
# Its changes reach main through one sync pull request (scripts/pr_sync.sh), so any open ship PR or
# ship/ branch is a leftover of preconquer-to-main, empty or not, and a second sync PR is a bug.
set -eu
# Keep the same work-branch selection in both workflow steps and the PR check.
BR=${PRECONQUER_WORK_BRANCH:-}
if [ -z "$BR" ]; then
  BR=$(git config --get-all preconquer.workBranch) || exit 1
fi
# The branch name also serves as the suffix of the pending-sync marker filename.
case "$BR" in
  ''|main|HEAD|-*|*/*) echo "invalid Preconquer work branch: $BR" >&2; exit 1 ;;
esac
git check-ref-format "refs/heads/$BR" || exit 1

HEADS=$(gh pr list --state open --limit 200 --json number,headRefName --jq '.[] | "#\(.number) \(.headRefName)"')
SHIP_PRS=$(printf '%s\n' "$HEADS" | awk -v p="ship/$BR/" 'index($2, p) == 1 {print $1}')
SYNC_PRS=$(printf '%s\n' "$HEADS" | awk -v b="$BR" '$2 == b {print $1}')
REMOTE_HEADS=$(git ls-remote --heads origin "ship/$BR/*")
SHIP_BRANCHES=$(printf '%s\n' "$REMOTE_HEADS" | awk '{print substr($2, 12)}')
bad=0
if [ -n "$SHIP_PRS" ]; then echo "FAIL: open ship PRs:" $SHIP_PRS; bad=1; fi
if [ -n "$SHIP_BRANCHES" ]; then echo "FAIL: ship branches left on origin:" $SHIP_BRANCHES; bad=1; fi
if [ "$(printf '%s' "$SYNC_PRS" | grep -c .)" -gt 1 ]; then echo "FAIL: more than one sync PR:" $SYNC_PRS; bad=1; fi
[ "$bad" -eq 0 ] || exit 1
echo "OK: no ship PR or ship branch is left; open sync PR: ${SYNC_PRS:-none}"
