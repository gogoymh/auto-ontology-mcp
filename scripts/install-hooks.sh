#!/usr/bin/env bash
# Turn on the lint hooks in .githooks for this clone and all its worktrees.
# - core.hooksPath=.githooks covers a plain clone.
# - Tools that set their own per-worktree hooksPath (Preconquer does) chain to
#   <git-common-dir>/hooks/<name>, so a shim there forwards to .githooks too.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
git config core.hooksPath .githooks
hooks="$(cd "$(git rev-parse --git-common-dir)" && pwd)/hooks"
mkdir -p "$hooks"
for name in pre-commit pre-merge-commit; do
  shim="$hooks/$name"
  if [ -e "$shim" ] && ! grep -q 'auto-ontology-mcp lint shim' "$shim"; then
    echo "install-hooks: $shim exists and is not ours; left alone" >&2
    continue
  fi
  cat > "$shim" <<SHIM
#!/usr/bin/env bash
# auto-ontology-mcp lint shim: run the worktree's .githooks/$name when it has one.
hook="\$(git rev-parse --show-toplevel)/.githooks/$name"
if [ -x "\$hook" ]; then exec "\$hook" "\$@"; fi
SHIM
  chmod +x "$shim"
  echo "install-hooks: wrote $shim" >&2
done
