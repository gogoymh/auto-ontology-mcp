#!/bin/sh
# Exit 0 when the Preconquer log shows the wf:1 ship loop stopped after step 1 became
# scripts/ship_guard.sh (AOM-244, registered 2026-12-17 22:55): the watch bot's probe has since
# gone quiet (exit 0), and no run pushed a ship branch or opened a ship PR.
#   SINCE="YYYY-MM-DD HH:MM" and PQ_LOG override the window and the log file.
set -eu
LOG="${PQ_LOG:-${PRECONQUER_HOME:-$HOME/.preconquer}/logs/preconquer.log}"
SINCE="${SINCE:-2026-12-17 22:55}"
BOT=preconquer-gogoymh-to-main
[ -f "$LOG" ] || { echo "FAIL: no log at $LOG"; exit 1; }
# Only lines the tool and the bot wrote (field 4); other lines may quote these words.
window() { awk -v s="$SINCE" -v who="$1" '$1" "$2 >= s && $4 == who' "$LOG"; }
if window preconquer-to-main: | grep -E 'opened pull request for ship/|pushed frozen snapshot branch'; then
  echo "FAIL: a ship branch or ship PR was made after $SINCE"
  exit 1
fi
if ! window bot: | grep -q "bot: $BOT probe exited 0"; then
  echo "FAIL: no quiet probe of @$BOT logged after $SINCE yet"
  exit 1
fi
echo "OK: @$BOT probe went quiet after $SINCE and no ship PR was opened"
