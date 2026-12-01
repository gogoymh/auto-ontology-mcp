#!/usr/bin/env bash
# Check that the latest completed run of a workflow passed and that no job carries a
# "Node.js 20 ... deprecated" annotation (an action still built for Node 20).
#
#   scripts/workflow_run_evidence.sh --workflow benchmark-baseline.yml --branch AOM-116 --event workflow_dispatch
#   scripts/workflow_run_evidence.sh --run 123456
# Offline (tests): --annotations FILE --conclusion success|failure
# The annotations file holds one "title: message" line per annotation.
set -euo pipefail

workflow="" branch="" event="" run="" notes="" conclusion=""
while [ $# -gt 0 ]; do
  case "$1" in
    --workflow) workflow="$2"; shift 2 ;;
    --branch) branch="$2"; shift 2 ;;
    --event) event="$2"; shift 2 ;;
    --run) run="$2"; shift 2 ;;
    --annotations) notes="$2"; shift 2 ;;
    --conclusion) conclusion="$2"; shift 2 ;;
    *) echo "workflow_run_evidence: unknown argument $1" >&2; exit 2 ;;
  esac
done

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
if [ -z "$notes" ]; then
  if [ -z "$run" ]; then
    [ -n "$workflow" ] && [ -n "$branch" ] || { echo "workflow_run_evidence: give --workflow and --branch, --run or --annotations" >&2; exit 2; }
    run="$(gh run list --workflow "$workflow" --branch "$branch" ${event:+--event "$event"} --status completed \
      --limit 1 --json databaseId --jq '.[0].databaseId // empty')"
    [ -n "$run" ] || { echo "workflow_run_evidence: no completed ${event:-} run of $workflow on $branch" >&2; exit 1; }
  fi
  conclusion="$(gh run view "$run" --json conclusion --jq .conclusion)"
  notes="$tmp/annotations.txt"
  : > "$notes"
  for job in $(gh run view "$run" --json jobs --jq '.jobs[].databaseId'); do
    gh api "repos/{owner}/{repo}/check-runs/$job/annotations" --jq '.[] | "\(.title): \(.message)"' >> "$notes"
  done
  echo "workflow_run_evidence: run $run: $conclusion, $(wc -l < "$notes" | tr -d ' ') annotation(s)" >&2
fi

[ "$conclusion" = success ] || { echo "workflow_run_evidence: run $conclusion, expected success" >&2; exit 1; }
if grep -qF 'Node.js 20' "$notes"; then
  echo "workflow_run_evidence: run still warns about Node.js 20 actions" >&2; grep -F 'Node.js 20' "$notes" >&2; exit 1
fi
echo "workflow_run_evidence: ok" >&2
