#!/bin/sh
# Step 1 of the Preconquer workflow "preconquer-gogoymh-ywdvic to main" (wf:1), registered verbatim (AOM-244).
# scripts/check_ship_guard_workflow.py fails when the registered step drifts from this file.
#
# Pushes the local work branch so step 3 (scripts/pr_sync.sh) can carry it to main in one sync pull
# request. It never runs `Preconquer-cua preconquer-to-main`: main refuses direct pushes (GH013), so all
# that tool can do here is open a second, ship/ pull request, and it first re-transplants commits that
# were already squash-merged (Preconquer #3372). Each rewrite gave the work branch new SHAs, which
# restarted the sync PR's CI and woke this workflow again through its ref watch. On 2026-12-17 that
# opened 24 empty ship PRs (#166-#189, AOM-244) and then, once a real change was waiting on CI, 17 more
# in 80 minutes (#190, #192-#207, AOM-255).
# With no file change against origin/main it only clears the pending-sync marker the probe reads.
TOP=$(git rev-parse --show-toplevel) || exit 1
cd "$TOP" || exit 1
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

git fetch -q --prune origin || exit 1
MAIN=$(git rev-parse --verify refs/remotes/origin/main) || exit 1

# Match the configured upstream even when its local branch has been renamed or its remote ref is gone.
# Keep the same-name fallback for branches created locally or from origin/main.
WORK_REFS=$(git for-each-ref --format='%(refname) %(upstream:remotename) %(upstream:remoteref)' refs/heads/) || exit 1
WORK_REF=$(printf '%s\n' "$WORK_REFS" | awk -v branch="refs/heads/$BR" '
  $2 == "origin" && $3 == branch && $1 != "refs/heads/main" { print $1; next }
  $1 == branch && (NF == 1 || ($2 == "origin" && $3 == "refs/heads/main")) { print $1; next }
  $1 == branch { conflict = 1 }
  END { if (conflict) exit 1 }
') || {
  echo "[ship-guard] $BR tracks an unexpected upstream" >&2
  exit 1
}
case "$WORK_REF" in
  *'
'*) echo "[ship-guard] multiple local branches match origin/$BR" >&2; exit 1 ;;
esac
LOCAL_BRANCH=${WORK_REF#refs/heads/}
LOCAL=""
if [ -n "$WORK_REF" ]; then LOCAL=$(git rev-parse --verify "$WORK_REF") || exit 1; fi
REMOTE=$(git rev-parse -q --verify "refs/remotes/origin/$BR" || true)
same() { [ -z "$1" ] || git diff --quiet "$MAIN" "$1" --; }
holds() { git merge-base --is-ancestor "$2" "$1"; }
if same "$LOCAL" && same "$REMOTE"; then
  echo "[ship-guard] $BR changes no file against origin/main; nothing to ship"
  m="$(git rev-parse --git-common-dir)/preconquer-pending-sync-$BR"
  if [ -f "$m" ]; then rm -f "$m" && echo "[ship-guard] cleared the pending-sync marker the probe reads"; fi
  exit 0
fi
if [ -z "$LOCAL" ] || [ "$LOCAL" = "$REMOTE" ] || holds "$MAIN" "$LOCAL"; then
  echo "[ship-guard] no local commit of $BR to push; step 3 syncs origin/$BR through one pull request"
elif [ -z "$REMOTE" ] || holds "$LOCAL" "$REMOTE"; then
  git push -q origin "${LOCAL}:refs/heads/$BR" || exit 1
  echo "[ship-guard] pushed $LOCAL_BRANCH to origin/$BR at $(git rev-parse --short "$LOCAL"); step 3 syncs it through one pull request"
elif holds "$REMOTE" "$LOCAL"; then
  echo "[ship-guard] local $LOCAL_BRANCH is behind origin/$BR; step 3 syncs origin/$BR through one pull request"
else
  echo "[ship-guard] local $LOCAL_BRANCH and origin/$BR diverged; merge origin/$BR into $LOCAL_BRANCH first" >&2
  exit 1
fi
