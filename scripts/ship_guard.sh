#!/bin/sh
# Step 1 of the Preconquer workflow "preconquer-gogoymh to main" (wf:1), registered verbatim (AOM-244).
# scripts/check_ship_guard_workflow.py fails when the registered step drifts from this file.
#
# Pushes local preconquer-gogoymh so step 3 (scripts/pr_sync.sh) can carry it to main in ONE sync pull
# request. It never runs `Preconquer-cua preconquer-to-main`: main refuses direct pushes (GH013), so all
# that tool can do here is open a second, ship/ pull request, and it first re-transplants commits that
# were already squash-merged (Preconquer #3372). Each rewrite gave preconquer-gogoymh new SHAs, which
# restarted the sync PR's CI and woke this workflow again through its ref watch. On 2026-12-17 that
# opened 24 empty ship PRs (#166-#189, AOM-244) and then, once a real change was waiting on CI, 17 more
# in 80 minutes (#190, #192-#207, AOM-255).
# With no file change against origin/main it only clears the pending-sync marker the probe reads.
BR=preconquer-gogoymh
git fetch -q --prune origin || exit 1
MAIN=refs/remotes/origin/main
LOCAL=$(git rev-parse -q --verify "refs/heads/$BR")
REMOTE=$(git rev-parse -q --verify "refs/remotes/origin/$BR")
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
  echo "[ship-guard] pushed $BR at $(git rev-parse --short "$LOCAL"); step 3 syncs it through one pull request"
elif holds "$REMOTE" "$LOCAL"; then
  echo "[ship-guard] local $BR is behind origin/$BR; step 3 syncs origin/$BR through one pull request"
else
  echo "[ship-guard] local $BR and origin/$BR diverged; pushed nothing, merge origin/$BR into $BR first" >&2
  exit 1
fi
