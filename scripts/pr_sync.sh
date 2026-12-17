#!/usr/bin/env bash
# Step 3 of the Preconquer workflow "preconquer-gogoymh to main" (wf:1), kept here so it is tested.
# The workflow runs this file as read from the local preconquer-gogoymh branch (or origin/main).
#
#   1) open, and merge once clean, a pull request from origin/preconquer-gogoymh to main, only when
#      that branch exists on origin and carries commits with a file change that main lacks
#   2) fast-forward local main to origin/main
#   3) realign preconquer-gogoymh to origin/main when the two have no file diff
#   4) delete merged local branches that no worktree has checked out
#
# GitHub deletes origin/preconquer-gogoymh when a sync pull request merges (delete_branch_on_merge),
# and step 1 of the workflow may push main past it. Run #165 (AOM-240) diffed the missing ref,
# read the error as "there is a diff" and asked GitHub for an empty pull request. A missing branch
# or one with no commits ahead of main is now "nothing to sync".
#
# This is the only pull request the workflow opens (AOM-255). While its required checks run, 1) leaves
# the pending-sync marker that the watching bot's probe (`preconquer-to-main --pending`) reads, so the
# next run comes within 10 minutes and merges it. Failed checks or a conflict clear the marker: another
# run cannot fix those, and a push to the branch starts one anyway.
# PR_SYNC_BRANCH overrides the branch name (tests).
set -euo pipefail
BR="${PR_SYNC_BRANCH:-preconquer-gogoymh}"
MARKER="$(git rev-parse --git-common-dir)/preconquer-pending-sync-$BR"
git fetch -q --prune origin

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
elif git diff --quiet "$ORIGIN_MAIN_SHA...$ORIGIN_WORK_SHA"; then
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
WORK_SHA=$(git rev-parse -q --verify "refs/heads/$BR" || true)
HOW=""
if [ -n "$WORK_SHA" ] && [ "$WORK_SHA" != "$ORIGIN_MAIN_SHA" ]; then
  if git merge-base --is-ancestor "$WORK_SHA" "$ORIGIN_MAIN_SHA"; then
    HOW=fast-forwarded
  elif [ "$WORK_SHA" = "$ORIGIN_WORK_SHA" ] && git diff --quiet "$ORIGIN_MAIN_SHA" "$WORK_SHA"; then
    HOW=realigned
  fi
fi
WORK_WT=$(git worktree list --porcelain | awk -v b="branch refs/heads/$BR" '/^worktree /{wt=substr($0,10)} $0==b{print wt; exit}')
if [ -n "$HOW" ] && [ -n "$WORK_WT" ]; then
  if [ -n "$(git -C "$WORK_WT" status --porcelain)" ]; then
    echo "[local-sync] skipped $BR realignment: worktree is dirty"
  else
    if [ "$HOW" = realigned ]; then
      git -C "$WORK_WT" reset -q --hard origin/main
      git -C "$WORK_WT" push -q --force-with-lease origin "$BR"
    else
      git -C "$WORK_WT" merge -q --ff-only origin/main
      if [ "$WORK_SHA" = "$ORIGIN_WORK_SHA" ]; then git -C "$WORK_WT" push -q origin "$BR"; fi
    fi
    echo "[local-sync] $HOW $BR to $ORIGIN_MAIN_SHA"
  fi
fi

# 4) Delete merged or squash-merged (remote gone) local branches not checked out in any worktree
WORKTREE_BRANCHES=$(git worktree list --porcelain | awk '/^branch refs\/heads\//{print substr($0,19)}')
git for-each-ref --format='%(refname:short) %(upstream:track)' refs/heads/ | while read -r br track; do
  if [ -z "$br" ] || [ "$br" = main ] || [ "$br" = "$BR" ]; then
    continue
  fi
  if printf '%s\n' "$WORKTREE_BRANCHES" | grep -qx "$br"; then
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
