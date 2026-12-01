#!/usr/bin/env bash
# Check what the GitHub "lint" job (ci.yml) really did on a pull request:
#   - its log has 'check.sh: uvx ruff@<uv.lock version> check --output-format=github'
#     (a fresh runner has no .venv, so check.sh must take the uvx path), and
#   - it passed (--expect pass) with no ruff or 'Node.js 20' annotation, or it failed with a <CODE> annotation (--expect F541).
#
#   scripts/ci_lint_evidence.sh --branch AOM-114 --expect pass
#   scripts/ci_lint_evidence.sh --run 123456 --expect F541
# Offline (tests): --log FILE --annotations FILE --conclusion success|failure
# The annotations file holds one "title: message" line per annotation.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

branch="" run="" expect="pass" log="" notes="" conclusion=""
while [ $# -gt 0 ]; do
  case "$1" in
    --branch) branch="$2"; shift 2 ;;
    --run) run="$2"; shift 2 ;;
    --expect) expect="$2"; shift 2 ;;
    --log) log="$2"; shift 2 ;;
    --annotations) notes="$2"; shift 2 ;;
    --conclusion) conclusion="$2"; shift 2 ;;
    *) echo "ci_lint_evidence: unknown argument $1" >&2; exit 2 ;;
  esac
done

locked="$(awk '/^name = "ruff"$/ { hit = 1; next }
  hit && /^version = / { gsub(/"/, "", $3); print $3; exit }
  /^\[\[package\]\]/ { hit = 0 }' "$root/uv.lock")"
[ -n "$locked" ] || { echo "ci_lint_evidence: no ruff version in uv.lock" >&2; exit 1; }

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
if [ -z "$log" ]; then
  if [ -z "$run" ]; then
    [ -n "$branch" ] || { echo "ci_lint_evidence: give --branch, --run or --log" >&2; exit 2; }
    run="$(gh run list --workflow ci.yml --branch "$branch" --event pull_request --status completed \
      --limit 1 --json databaseId --jq '.[0].databaseId // empty')"
    [ -n "$run" ] || { echo "ci_lint_evidence: no completed pull_request ci run on $branch" >&2; exit 1; }
  fi
  job="$(gh run view "$run" --json jobs --jq '.jobs[] | select(.name == "lint") | "\(.databaseId) \(.conclusion)"')"
  [ -n "$job" ] || { echo "ci_lint_evidence: run $run has no lint job" >&2; exit 1; }
  job_id="${job%% *}" conclusion="${job#* }"
  log="$tmp/lint.log" notes="$tmp/annotations.txt"
  gh run view "$run" --job "$job_id" --log > "$log"
  gh api "repos/{owner}/{repo}/check-runs/$job_id/annotations" --jq '.[] | "\(.title): \(.message)"' > "$notes"
  echo "ci_lint_evidence: run $run lint job $job_id: $conclusion" >&2
fi

want="check.sh: uvx ruff@$locked check --output-format=github"
if ! grep -qF "$want" "$log"; then
  echo "ci_lint_evidence: lint log lacks '$want'" >&2
  grep -F "check.sh:" "$log" >&2 || true
  exit 1
fi
echo "ci_lint_evidence: found '$want'" >&2

if [ "$expect" = pass ]; then
  [ "$conclusion" = success ] || { echo "ci_lint_evidence: lint job $conclusion, expected success" >&2; exit 1; }
  if [ -n "$notes" ] && grep -qi 'ruff (' "$notes"; then
    echo "ci_lint_evidence: passing lint job carries ruff annotations" >&2; cat "$notes" >&2; exit 1
  fi
  # An action built for Node 20 makes GitHub annotate the job "Node.js 20 ... deprecated".
  if [ -n "$notes" ] && grep -qF 'Node.js 20' "$notes"; then
    echo "ci_lint_evidence: lint job still warns about Node.js 20 actions" >&2; grep -F 'Node.js 20' "$notes" >&2; exit 1
  fi
else
  [ "$conclusion" = failure ] || { echo "ci_lint_evidence: lint job $conclusion, expected failure" >&2; exit 1; }
  grep -qiF "ruff ($expect)" "${notes:-/dev/null}" || {
    echo "ci_lint_evidence: no 'ruff ($expect)' annotation" >&2; cat "${notes:-/dev/null}" >&2; exit 1; }
  echo "ci_lint_evidence: annotation $(grep -iF "ruff ($expect)" "$notes" | head -1)" >&2
fi
echo "ci_lint_evidence: ok ($expect)" >&2
