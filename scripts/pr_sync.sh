#!/usr/bin/env bash
# Step 3 of the Preconquer workflow "preconquer-gogoymh-ywdvic to main" (wf:1), kept here so it is tested.
# The workflow runs this file as read from the local integration branch (or origin/main).
#
#   1) open, and merge once clean, a pull request from the origin work branch to main, only when
#      that branch exists on origin and carries commits with a file change that main lacks
#   2) fast-forward local main to origin/main
#   3) realign the integration branch to origin/main when the two have no file diff
#   4) delete merged local branches that no worktree has checked out
#
# GitHub can delete the origin work branch when a sync pull request merges (delete_branch_on_merge),
# and step 1 of the workflow may push main past it. Run #165 (AOM-240) diffed the missing ref,
# read the error as "there is a diff" and asked GitHub for an empty pull request. A missing branch
# or one with no commits ahead of main is now "nothing to sync".
#
# This is the only pull request the workflow opens (AOM-255). While its required checks run, 1) leaves
# the pending-sync marker that the watching bot's probe (`preconquer-to-main --pending`) reads, so the
# next run comes within 10 minutes and merges it. Failed checks or a conflict clear the marker: another
# run cannot fix those, and a push to the branch starts one anyway.
set -euo pipefail
TOP=$(git rev-parse --show-toplevel)
cd "$TOP"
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

git fetch -q --prune origin

# Match the configured upstream even when its local branch has been renamed or its remote ref is gone.
# Keep the same-name fallback for branches created locally or from origin/main.
WORK_REFS=$(git for-each-ref --format='%(refname) %(upstream:remotename) %(upstream:remoteref)' refs/heads/) || exit 1
WORK_REF=$(printf '%s\n' "$WORK_REFS" | awk -v branch="refs/heads/$BR" '
  $2 == "origin" && $3 == branch && $1 != "refs/heads/main" { print $1; next }
  $1 == branch && (NF == 1 || ($2 == "origin" && $3 == "refs/heads/main")) { print $1; next }
  $1 == branch { conflict = 1 }
  END { if (conflict) exit 1 }
') || {
  echo "[pr-sync] $BR tracks an unexpected upstream" >&2
  exit 1
}
case "$WORK_REF" in
  *'
'*) echo "[pr-sync] multiple local branches match origin/$BR" >&2; exit 1 ;;
esac
LOCAL_BRANCH=${WORK_REF#refs/heads/}
MARKER="$(git rev-parse --git-common-dir)/preconquer-pending-sync-$BR"

# Mark PR $1 as waiting. The time makes each run's marker new to the probe.
mark_pending() {
  echo "sync pull request #$1 into main waits on required checks (left $(date '+%Y-%m-%d %H:%M:%S'))" > "$MARKER"
  echo "[pr-sync] PR #$1 is $2: $3; the probe runs this again within 10 minutes"
}
stop_waiting() {
  rm -f "$MARKER"
  echo "[pr-sync] PR #$1 is $2: $3; left open, not retried until $BR changes or the daily run"
}

ORIGIN_MAIN_SHA=$(git rev-parse refs/remotes/origin/main)
ORIGIN_WORK_SHA=$(git rev-parse -q --verify "refs/remotes/origin/$BR" || true)

# 1) Pull request from origin/$BR to main
if [ -z "$ORIGIN_WORK_SHA" ]; then
  rm -f "$MARKER"
  echo "[pr-sync] origin has no $BR branch (deleted after its pull request merged); nothing to sync"
elif [ "$(git rev-list --count "$ORIGIN_MAIN_SHA..$ORIGIN_WORK_SHA")" -eq 0 ]; then
  rm -f "$MARKER"
  echo "[pr-sync] origin/$BR has no commits ahead of origin/main; nothing to sync"
elif git diff --quiet "$ORIGIN_MAIN_SHA" "$ORIGIN_WORK_SHA" -- ||
     git diff --quiet "$ORIGIN_MAIN_SHA...$ORIGIN_WORK_SHA" --; then
  rm -f "$MARKER"
  echo "[pr-sync] origin/$BR changes no file against origin/main; nothing to sync"
else
  PR=$(gh pr list --base main --head "$BR" --state open --json number --jq '.[0].number // empty')
  if [ -z "$PR" ]; then
    URL=$(gh pr create --base main --head "$BR" \
      --title "Sync $BR to main" \
      --body "Automated sync from \`$BR\` to \`main\` (direct push to \`main\` is blocked by repository rules).")
    echo "[pr-sync] opened PR: $URL"
    PR=$(gh pr list --base main --head "$BR" --state open --json number --jq '.[0].number // empty')
  else
    echo "[pr-sync] PR #$PR already open"
  fi
  STATE=$(gh pr view "$PR" --json mergeStateStatus --jq '.mergeStateStatus')
  if [ "$STATE" = "CLEAN" ]; then
    gh pr merge "$PR" --merge
    rm -f "$MARKER"
    echo "[pr-sync] merged PR #$PR into main (preserving ancestry for fast-forward sync)"
    git fetch -q --prune origin
    ORIGIN_MAIN_SHA=$(git rev-parse refs/remotes/origin/main)
    ORIGIN_WORK_SHA=$(git rev-parse -q --verify "refs/remotes/origin/$BR" || true)
  elif [ "$STATE" = "DIRTY" ]; then
    stop_waiting "$PR" "$STATE" "it conflicts with main"
  else
    # Distinct buckets of the required checks; empty while CI has not registered any yet.
    CHECKS=$(gh pr checks "$PR" --required --json bucket --jq 'map(.bucket) | unique | join(" ")' 2>/dev/null || true)
    case " $CHECKS " in
      *" fail "* | *" cancel "*) stop_waiting "$PR" "$STATE" "a required check failed" ;;
      *" pending "*) mark_pending "$PR" "$STATE" "required checks are running" ;;
      *)
        # No check yet, or all passed and GitHub has not caught up: worth one more run, not a loop.
        if [ -f "$MARKER" ]; then
          stop_waiting "$PR" "$STATE" "no required check is running (${CHECKS:-none reported})"
        else
          mark_pending "$PR" "$STATE" "no required check is running yet (${CHECKS:-none reported})"
        fi
        ;;
    esac
  fi
fi

# 2) Fast-forward local main to origin/main
MAIN_SHA=$(git rev-parse -q --verify refs/heads/main || true)
if [ -n "$MAIN_SHA" ] && [ "$MAIN_SHA" != "$ORIGIN_MAIN_SHA" ]; then
  if git merge-base --is-ancestor "$MAIN_SHA" "$ORIGIN_MAIN_SHA"; then
    MAIN_WT=$(git worktree list --porcelain | awk '/^worktree /{wt=substr($0,10)} /^branch refs\/heads\/main$/{print wt; exit}')
    if [ -n "$MAIN_WT" ]; then
      if [ -z "$(git -C "$MAIN_WT" status --porcelain)" ]; then
        git -C "$MAIN_WT" merge -q --ff-only origin/main
        echo "[local-sync] fast-forwarded local main to $ORIGIN_MAIN_SHA"
      else
        echo "[local-sync] skipped local main fast-forward: working tree is dirty"
      fi
    else
      git update-ref refs/heads/main "$ORIGIN_MAIN_SHA" "$MAIN_SHA"
      echo "[local-sync] updated local main ref to $ORIGIN_MAIN_SHA"
    fi
  else
    echo "[local-sync] skipped local main fast-forward: local main has commits not on origin/main"
  fi
fi

# 3) Bring $BR (local, and origin's when it still exists) up to origin/main: a fast-forward when main
#    already holds it, a reset when only stale pre-squash commits with zero file diff are left (they
#    otherwise make the next sync pull request conflict)
WORK_SHA=""
if [ -n "$WORK_REF" ]; then WORK_SHA=$(git rev-parse --verify "$WORK_REF"); fi
HOW=""
if [ -n "$WORK_SHA" ] && [ "$WORK_SHA" != "$ORIGIN_MAIN_SHA" ]; then
  if git merge-base --is-ancestor "$WORK_SHA" "$ORIGIN_MAIN_SHA"; then
    HOW=fast-forwarded
  elif { [ -z "$ORIGIN_WORK_SHA" ] || [ "$ORIGIN_WORK_SHA" = "$WORK_SHA" ] ||
         [ "$ORIGIN_WORK_SHA" = "$ORIGIN_MAIN_SHA" ]; } &&
       git diff --quiet "$ORIGIN_MAIN_SHA" "$WORK_SHA" --; then
    HOW=realigned
  fi
fi
if [ -n "$HOW" ]; then
  WORK_WT=$(git worktree list --porcelain | awk -v b="branch $WORK_REF" '/^worktree /{wt=substr($0,10)} $0==b{print wt; exit}')
  if [ -n "$WORK_WT" ]; then
    WORK_STATUS=$(git -C "$WORK_WT" status --porcelain)
  else
    WORK_STATUS=""
  fi
  if [ -n "$WORK_STATUS" ]; then
    echo "[local-sync] skipped $LOCAL_BRANCH realignment: worktree is dirty"
  else
    # Update the remote first. A rejected lease leaves the local ref intact for the next run.
    if [ "$WORK_SHA" = "$ORIGIN_WORK_SHA" ]; then
      if [ "$HOW" = realigned ]; then
        git push -q --force-with-lease="refs/heads/$BR:$ORIGIN_WORK_SHA" origin "$ORIGIN_MAIN_SHA:refs/heads/$BR"
      else
        git push -q origin "$ORIGIN_MAIN_SHA:refs/heads/$BR"
      fi
    fi
    if [ -z "$WORK_WT" ]; then
      git update-ref "$WORK_REF" "$ORIGIN_MAIN_SHA" "$WORK_SHA"
    else
      if [ "$(git -C "$WORK_WT" symbolic-ref HEAD)" != "$WORK_REF" ] ||
         [ "$(git -C "$WORK_WT" rev-parse HEAD)" != "$WORK_SHA" ]; then
        echo "[local-sync] $LOCAL_BRANCH changed during realignment" >&2
        exit 1
      fi
      if [ "$HOW" = realigned ]; then
        git -C "$WORK_WT" reset -q --keep "$ORIGIN_MAIN_SHA"
      else
        git -C "$WORK_WT" merge -q --ff-only "$ORIGIN_MAIN_SHA"
      fi
    fi
    echo "[local-sync] $HOW $LOCAL_BRANCH to $ORIGIN_MAIN_SHA"
  fi
fi

# 4) Delete merged or squash-merged (remote gone) local branches not checked out in any worktree
WORKTREE_BRANCHES=$(git worktree list --porcelain | awk '/^branch refs\/heads\//{print substr($0,19)}')
git for-each-ref --format='%(refname:short) %(upstream:track)' refs/heads/ | while read -r br track; do
  if [ -z "$br" ] || [ "$br" = main ] || [ "$br" = "$LOCAL_BRANCH" ]; then
    continue
  fi
  # Former integration branches can still coexist with the configured branch.
  case "$br" in preconquer|preconquer-*) continue ;; esac
  if printf '%s\n' "$WORKTREE_BRANCHES" | grep -Fxq -- "$br"; then
    continue
  fi
  if git merge-base --is-ancestor "refs/heads/$br" "$ORIGIN_MAIN_SHA"; then
    git branch -q -d "$br"
    echo "[local-sync] deleted merged local branch: $br"
  elif [ "$track" = "[gone]" ] && [ "$(gh pr list --head "$br" --state merged --json number --jq 'length' 2>/dev/null || echo 0)" -gt 0 ]; then
    git branch -q -D "$br"
    echo "[local-sync] deleted squash-merged local branch (remote gone): $br"
  fi
done
