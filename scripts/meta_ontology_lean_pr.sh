#!/bin/sh
# Last step of the "meta-ontology-lean 추적" workflow: open a pull request against main with only the
# changes of the mission that followed gogoymh/meta-ontology-lean.
#
#   sh scripts/meta_ontology_lean_pr.sh [COMMIT]   # default: $PRECONQUER_BOT_COMMIT (the mission's merge)
#
# The mission's changes (COMMIT^1..COMMIT) are applied on top of $MOL_PR_REMOTE/$MOL_PR_BASE (origin/main)
# in a throwaway worktree and pushed as meta-ontology-lean/<reviewed upstream commit>, so the pull
# request holds this change alone. When they do not apply there (main lags behind the mission's
# branch), the branch carries COMMIT with its history instead. A mission that only recorded the
# reviewed commit (nothing to follow) opens no pull request: that record reaches main with the
# nightly sync. Reruns update the same branch and reuse its open pull request.
set -eu
log() { echo "[mol-pr] $*"; }

commit=${1:-${PRECONQUER_BOT_COMMIT:-}}
if [ -z "$commit" ]; then
  log "no mission commit: pass one or set PRECONQUER_BOT_COMMIT"
  exit 1
fi
base=${MOL_PR_BASE:-main}
remote=${MOL_PR_REMOTE:-origin}
state=scripts/meta_ontology_lean_state.json
upstream=https://github.com/gogoymh/meta-ontology-lean

commit=$(git rev-parse --verify "$commit^{commit}")
parent=$(git rev-parse --verify "$commit^1")
changed=$(git diff --name-only "$parent" "$commit")
if [ -z "$changed" ]; then
  log "mission $commit changed nothing: no pull request"
  exit 0
fi
if [ "$changed" = "$state" ]; then
  log "only $state changed: meta-ontology-lean needed no change here, no pull request"
  exit 0
fi

reviewed_at() { git show "$1:$state" 2>/dev/null | sed -n 's/.*"reviewed": *"\([0-9a-f]*\)".*/\1/p' | head -n 1; }
new=$(reviewed_at "$commit")
old=$(reviewed_at "$parent")
tag=$(printf '%s' "${new:-$commit}" | cut -c1-12)
branch="meta-ontology-lean/$tag"
title=$(git log --no-merges --reverse --format=%s "$parent..$commit" | head -n 1)
[ -n "$title" ] || title=$(git log -1 --format=%s "$commit")

git fetch -q "$remote" "$base"
tmp=$(mktemp -d)
wt="$tmp/wt"
cleanup() { git worktree remove --force "$wt" >/dev/null 2>&1 || true; rm -rf "$tmp"; }
trap cleanup EXIT
git worktree add -q --detach "$wt" "$remote/$base"
git diff --binary "$parent" "$commit" >"$tmp/change.patch"
if git -C "$wt" apply --3way --index "$tmp/change.patch" >"$tmp/apply.log" 2>&1 &&
   ! git -C "$wt" diff --cached --quiet; then
  git -C "$wt" -c core.hooksPath=/dev/null commit -q -m "$title" \
    -m "Follows $upstream up to ${new:-unknown}."
  head=$(git -C "$wt" rev-parse HEAD)
  scope="Only the changes of mission merge \`$commit\`, applied on \`$base\`."
else
  sed 's/^/[mol-pr]   /' "$tmp/apply.log"
  log "the change does not apply cleanly on $remote/$base: the branch carries $commit with its history"
  head=$commit
  scope="Mission merge \`$commit\` with its history: its changes did not apply cleanly on \`$base\` alone."
fi
git push -q -f "$remote" "$head:refs/heads/$branch"
log "pushed $branch at $head"

compare="$upstream/commits"
[ -n "$old" ] && [ -n "$new" ] && compare="$upstream/compare/$(printf '%s' "$old" | cut -c1-12)...$tag"
body=$(cat <<BODY
Follows changes in [gogoymh/meta-ontology-lean]($upstream) that touch what this server accepts or documents ($compare).

Commits:
$(git log --no-merges --reverse --format='- %s' "$parent..$commit")

Files:
$(printf '%s\n' "$changed" | sed 's/^/- `/; s/$/`/')

$scope
Opened by the daily meta-ontology-lean tracking workflow.
BODY
)
pr=$(gh pr list --base "$base" --head "$branch" --state open --json url --jq '.[0].url // empty')
if [ -n "$pr" ]; then
  gh pr edit "$pr" --title "$title" --body "$body" >/dev/null
  log "updated open pull request $pr"
else
  pr=$(gh pr create --base "$base" --head "$branch" --title "$title" --body "$body")
  log "opened pull request $pr"
fi
