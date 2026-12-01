#!/usr/bin/env bash
# Turn on the lint hooks in .githooks for this clone and all its worktrees.
# - core.hooksPath=.githooks covers a plain clone.
# - Tools that set their own hooksPath (Preconquer does) often chain to
#   <git-common-dir>/hooks/<name>, so a shim there forwards to .githooks too.
# - Some of those folders lack pre-commit or pre-merge-commit outright (Preconquer's
#   merge folder has no pre-merge-commit, a fresh mission folder only commit-msg), so
#   git would skip lint there. Every worktree's hooks folder gets a shim for a missing
#   hook; hooks the tool wrote itself are never touched.
# --repair: only add missing shims, quietly (the pre-commit hook runs this, so a tool
#   that rebuilds its hooks folder gets the shims back on the next commit).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
# Inside a hook git exports GIT_DIR, GIT_INDEX_FILE and the like for the calling
# worktree; drop them so `git -C <other worktree>` reads that worktree's config.
unset $(git rev-parse --local-env-vars)
repair=0
[ "${1:-}" = --repair ] && repair=1
log() { [ "$repair" = 1 ] || echo "install-hooks: $*" >&2; }
marker='auto-ontology-mcp lint shim'

# write_shim <dir> <name>: add our forwarding hook unless a foreign one is there.
write_shim() {
  local shim="$1/$2" tmp
  if [ -e "$shim" ] && ! grep -q "$marker" "$shim"; then
    log "$shim exists and is not ours; left alone"
    return 0
  fi
  if [ -e "$shim" ] && [ "$repair" = 1 ]; then return 0; fi
  tmp="$shim.tmp.$$"
  cat > "$tmp" <<SHIM
#!/usr/bin/env bash
# $marker: run the worktree's .githooks/$2 when it has one.
hook="\$(git rev-parse --show-toplevel)/.githooks/$2"
if [ -x "\$hook" ]; then exec "\$hook" "\$@"; fi
SHIM
  chmod +x "$tmp"
  mv -f "$tmp" "$shim"  # atomic: worktrees may repair at the same time
  log "wrote $shim"
}

[ "$repair" = 1 ] || git config core.hooksPath .githooks
common="$(cd "$(git rev-parse --git-common-dir)" && pwd)"
dirs=("$common/hooks")
while IFS= read -r line; do
  case "$line" in worktree\ *) ;; *) continue ;; esac
  wt="${line#worktree }"
  [ -d "$wt" ] || continue
  path="$(git -C "$wt" config core.hooksPath 2>/dev/null || true)"
  [ -n "$path" ] || continue
  case "$path" in /*) ;; *) path="$wt/$path" ;; esac
  [ -d "$path" ] || continue
  path="$(cd "$path" && pwd)"
  [ "$path" = "$(cd "$wt" && pwd)/.githooks" ] && continue  # the repo's own hooks
  dirs+=("$path")
done < <(git worktree list --porcelain)

seen=" "
for dir in "${dirs[@]}"; do
  case "$seen" in *" $dir "*) continue ;; esac
  seen="$seen$dir "
  mkdir -p "$dir"
  for name in pre-commit pre-merge-commit; do
    write_shim "$dir" "$name" || log "could not write $dir/$name"
  done
done
