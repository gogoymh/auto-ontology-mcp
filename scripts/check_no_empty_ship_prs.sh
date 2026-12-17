#!/bin/sh
# Exit 1 while an empty ship PR or ship branch of preconquer-gogoymh is left on GitHub (AOM-244).
# "Empty" means it changes no file against origin/main: what the preconquer-to-main heal loop opened
# every 10 minutes on 2026-12-17 (#166-#189). A ship branch that carries real changes is fine.
set -eu
PREFIX=ship/preconquer-gogoymh/
EMPTY_PRS=$(gh pr list --state open --limit 200 --json number,headRefName,changedFiles \
  --jq ".[] | select(.headRefName | startswith(\"$PREFIX\")) | select(.changedFiles == 0) | \"#\(.number)\"")
if [ -n "$EMPTY_PRS" ]; then
  echo "FAIL: open ship PRs that change no file:" $EMPTY_PRS
  exit 1
fi
git fetch -q origin main
left=0
for ref in $(git ls-remote --heads origin "$PREFIX*" | awk '{print $2}'); do
  git fetch -q origin "$ref"
  if git diff --quiet refs/remotes/origin/main FETCH_HEAD --; then
    echo "FAIL: ${ref#refs/heads/} changes no file against origin/main"
    left=1
  fi
done
[ "$left" -eq 0 ] || exit 1
echo "OK: no empty ship PR or ship branch of preconquer-gogoymh is left"
