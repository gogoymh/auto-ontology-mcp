#!/usr/bin/env bash
# Check what check_action_runtimes.sh really did in the GitHub "lint" job (ci.yml) of a pull request:
#   - gh api worked with the workflow's GITHUB_TOKEN (no "has no action.yml" line), and
#   - --expect pass:   the job passed and every action logged "runs on node24|composite|docker";
#   - --expect node20: the job failed on "actions/checkout@v4 runs on node20" and the FAIL line.
#
#   scripts/ci_runtime_evidence.sh --branch AOM-118-runtime-pass --expect pass
#   scripts/ci_runtime_evidence.sh --run 123456 --expect node20
# Offline (tests): --log FILE --conclusion success|failure
set -euo pipefail

branch="" run="" expect="pass" log="" conclusion=""
while [ $# -gt 0 ]; do
  case "$1" in
    --branch) branch="$2"; shift 2 ;;
    --run) run="$2"; shift 2 ;;
    --expect) expect="$2"; shift 2 ;;
    --log) log="$2"; shift 2 ;;
    --conclusion) conclusion="$2"; shift 2 ;;
    *) echo "ci_runtime_evidence: unknown argument $1" >&2; exit 2 ;;
  esac
done
case "$expect" in pass|node20) ;; *) echo "ci_runtime_evidence: --expect pass|node20" >&2; exit 2 ;; esac

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
if [ -z "$log" ]; then
  if [ -z "$run" ]; then
    [ -n "$branch" ] || { echo "ci_runtime_evidence: give --branch, --run or --log" >&2; exit 2; }
    run="$(gh run list --workflow ci.yml --branch "$branch" --event pull_request --status completed \
      --limit 1 --json databaseId --jq '.[0].databaseId // empty')"
    [ -n "$run" ] || { echo "ci_runtime_evidence: no completed pull_request ci run on $branch" >&2; exit 1; }
  fi
  job="$(gh run view "$run" --json jobs --jq '.jobs[] | select(.name == "lint") | "\(.databaseId) \(.conclusion)"')"
  [ -n "$job" ] || { echo "ci_runtime_evidence: run $run has no lint job" >&2; exit 1; }
  job_id="${job%% *}" conclusion="${job#* }"
  log="$tmp/lint.log"
  gh run view "$run" --job "$job_id" --log > "$log"
  echo "ci_runtime_evidence: run $run lint job $job_id: $conclusion" >&2
fi

lines="$tmp/runtimes.txt"
grep -oE 'check_action_runtimes: .*' "$log" | tr -d '\r' > "$lines" || true
[ -s "$lines" ] || { echo "ci_runtime_evidence: lint log has no check_action_runtimes output" >&2; exit 1; }
cat "$lines" >&2
if grep -qF 'has no action.yml' "$lines"; then
  echo "ci_runtime_evidence: gh api failed in CI (GITHUB_TOKEN)" >&2; exit 1
fi
grep -qE ' runs on ' "$lines" || { echo "ci_runtime_evidence: no 'runs on' line" >&2; exit 1; }

if [ "$expect" = pass ]; then
  [ "$conclusion" = success ] || { echo "ci_runtime_evidence: lint job $conclusion, expected success" >&2; exit 1; }
  if grep -E ' runs on ' "$lines" | grep -vqE ' runs on (node24|composite|docker)$'; then
    echo "ci_runtime_evidence: an action does not run on node24" >&2; exit 1
  fi
  grep -qF 'FAIL' "$lines" && { echo "ci_runtime_evidence: FAIL line in a passing job" >&2; exit 1; }
else
  [ "$conclusion" = failure ] || { echo "ci_runtime_evidence: lint job $conclusion, expected failure" >&2; exit 1; }
  grep -qxF 'check_action_runtimes: actions/checkout@v4 runs on node20' "$lines" || {
    echo "ci_runtime_evidence: no 'actions/checkout@v4 runs on node20' line" >&2; exit 1; }
  grep -qF 'check_action_runtimes: FAIL' "$lines" || { echo "ci_runtime_evidence: no FAIL line" >&2; exit 1; }
fi
echo "ci_runtime_evidence: ok ($expect)" >&2
