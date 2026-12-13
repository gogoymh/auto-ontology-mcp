#!/bin/sh
# Probe of the meta-ontology-lean workflow: exit 0 when gogoymh/meta-ontology-lean has no new PR
# that touches what this project follows (scripts/meta_ontology_lean_state.json), 1 with those PRs printed.
#
# The trigger runs it in the project's main checkout, which lags behind the branch missions merge into,
# so the scout and its state are read from that branch (MOL_STATE_REF, default preconquer-gogoymh):
# a mission that recorded a new reviewed commit there is seen the next day even before main has it.
# Before this script's own mission is merged the branch has no state, and the probe says "nothing".
ref=${MOL_STATE_REF:-preconquer-gogoymh}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
if ! git show "$ref:scripts/upstream_scout.py" >"$tmp/upstream_scout.py" 2>/dev/null ||
   ! git show "$ref:scripts/meta_ontology_lean_state.json" >"$tmp/state.json" 2>/dev/null; then
  echo "[mol-probe] $ref has no scripts/meta_ontology_lean_state.json yet: nothing to follow" >&2
  exit 0
fi
python3 "$tmp/upstream_scout.py" --state "$tmp/state.json" --up-to-date --relevant
