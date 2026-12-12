#!/bin/sh
# Probe of the ontology-anything bot: exit 0 when gogoymh/ontology-anything has no new PR that
# touches what this project follows (scripts/ontology_anything_state.json), 1 with those PRs printed.
#
# The bot runs it in the project's main checkout, which lags behind the branch missions merge into,
# so the scout and its state are read from that branch (OA_STATE_REF, default preconquer-gogoymh):
# a mission that recorded a new reviewed commit there is seen the next day even before main has it.
# Before this script's own mission is merged the branch has no state, and the probe says "nothing".
ref=${OA_STATE_REF:-preconquer-gogoymh}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
if ! git show "$ref:scripts/upstream_scout.py" >"$tmp/upstream_scout.py" 2>/dev/null ||
   ! git show "$ref:scripts/ontology_anything_state.json" >"$tmp/state.json" 2>/dev/null; then
  echo "[oa-probe] $ref has no scripts/ontology_anything_state.json yet: nothing to follow" >&2
  exit 0
fi
python3 "$tmp/upstream_scout.py" --state "$tmp/state.json" --up-to-date --relevant
