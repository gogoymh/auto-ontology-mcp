#!/bin/sh
# Step 1 of the Preconquer workflow "preconquer-gogoymh to main" (wf:1), registered verbatim (AOM-244).
# scripts/check_ship_guard_workflow.py fails when the registered step drifts from this file.
#
# preconquer-to-main re-transplants ship commits GitHub already squash-merged ("healed", Preconquer
# #3372), so on a branch with no file change it made new commits, was refused a direct push to main
# (GH013) and opened an empty ship PR: 24 of them (#166-#189) on 2026-12-17, one per 10-minute probe.
# Until that is fixed, ship only when preconquer-gogoymh (local or origin) changes a file against
# origin/main, and clear the pending-sync marker the probe reads so the watcher goes quiet.
BR=preconquer-gogoymh
git fetch -q --prune origin || exit 1
same() { ! git rev-parse -q --verify "$1" >/dev/null || git diff --quiet refs/remotes/origin/main "$1" --; }
if same "refs/heads/$BR" && same "refs/remotes/origin/$BR"; then
  echo "[ship-guard] $BR changes no file against origin/main; skipped preconquer-to-main, no ship PR opened"
  m="$(git rev-parse --git-common-dir)/preconquer-pending-sync-$BR"
  if [ -f "$m" ]; then rm -f "$m" && echo "[ship-guard] cleared the pending-sync marker the probe reads"; fi
  exit 0
fi
CLASH_HAND_OFF=1 Preconquer-cua preconquer-to-main
