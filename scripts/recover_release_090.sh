#!/usr/bin/env bash
set -eu -o pipefail
git fetch -q origin main --tags
marker="$(git rev-parse --path-format=absolute --git-common-dir)/aom-258-published"
test ! -f "$marker" || exit 0
target=$(git log --first-parent -1 -G '^version = "0\.9\.0"$' --format=%H origin/main -- pyproject.toml)
test -n "$target"
git diff --exit-code 2a76114d564fdaf68fad06a2d9f7fc4a798a6878 "$target" -- pyproject.toml CITATION.cff README.md src/auto_ontology_mcp/__init__.py uv.lock
tmp=$(mktemp -d)
git worktree add --quiet --detach "$tmp/tree" "$target"
trap 'cd /; git -C "$tmp/tree" worktree remove --force "$tmp/tree"; rm -rf "$tmp"' EXIT
cd "$tmp/tree"
t=v0.9.0
test "$target" = 51c6265ee16d60368c2d71697d2a22ca10b0b3d3
test "$(git ls-remote origin "refs/tags/$t^{}" | cut -f1)" = "$target"
git show origin/main:scripts/check_releases.sh > "$tmp/check_releases.sh"
check_release() { bash "$tmp/check_releases.sh" "$@"; }
state="$marker.run"
if (set -C; : > "$state") 2>/dev/null; then
  url=$(gh workflow run release.yml --ref main -f tag="$t" -f commit="$target")
  run=${url##*/}
  [[ "$run" =~ ^[0-9]+$ ]]
  echo "$run" > "$state.tmp"
  mv "$state.tmp" "$state"
fi
if [[ ! -s "$state" ]]; then
  # A previous invocation may have stopped after dispatch but before saving its ID.
  run=$(gh run list --workflow release.yml --event workflow_dispatch --branch main \
    --json databaseId,displayTitle | jq -er --arg title "Release $t $target" \
    '[.[] | select(.displayTitle == $title)][0].databaseId // empty')
  echo "$run" > "$state"
fi
read -r run < "$state"
[[ "$run" =~ ^[0-9]+$ ]]
export AOM_RELEASE_RUN_ID="$run"
gh run watch "$run" --exit-status
check_release auto "$t"
git show -s --format=%b 2a76114d564fdaf68fad06a2d9f7fc4a798a6878 > "$tmp/notes"
gh release view "$t" --json body --jq .body > "$tmp/body"
python3 - "$tmp" <<'PY'
from pathlib import Path
import sys
p = Path(sys.argv[1])
notes = (p/'notes').read_text().strip()
body = (p/'body').read_text()
if not body.startswith(notes):
    (p/'body').write_text(notes + '\n\n' + body)
PY
gh release edit "$t" --notes-file "$tmp/body" --latest
uv lock --check
 uv run --locked python -c '
import tomllib
from pathlib import Path
from auto_ontology_mcp import __version__
def test_release_090_versions():
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    packages = tomllib.loads(Path("uv.lock").read_text())["package"]
    assert __version__ == project["version"] == "0.9.0"
    assert [p["version"] for p in packages if p["name"] == "auto-ontology-mcp"] == ["0.9.0"]
test_release_090_versions()'
uv run --locked pytest -q tests/test_citation.py
grep -Fx 'version: 0.9.0' CITATION.cff
stamp=$(gh release view v0.9.0 --json publishedAt --jq .publishedAt)
day=$(uv run --locked python -c 'from datetime import datetime; from zoneinfo import ZoneInfo; import sys; print(datetime.fromisoformat(sys.argv[1]).astimezone(ZoneInfo("Asia/Seoul")).date())' "$stamp")
grep -Fx "date-released: $day" CITATION.cff
git worktree add --quiet --detach "$tmp/main" origin/main
(cd "$tmp/main" && scripts/check_releases.sh workflow)
git worktree remove "$tmp/main"
git fetch origin main --tags
check_release tagged v0.9.0
target=$(git log --first-parent -1 -G '^version = "0\.9\.0"$' --format=%H origin/main -- pyproject.toml)
remote=$(git ls-remote --exit-code origin 'refs/tags/v0.9.0^{}' | cut -f1)
test -n "$target"
test "$target" = "$remote"
test "$remote" = "$(git rev-parse 'v0.9.0^{commit}')"
check_release published
check_release latest
check_release auto v0.9.0
test "$(gh release view --json tagName --jq .tagName)" = v0.9.0
notes=$(gh release view v0.9.0 --json body --jq .body)
for item in '#128' '#130' '#127' '#137' AOM-217 AOM-206 AOM-207 AOM-199 AOM-234 AOM-261 AOM-257 AOM-225 AOM-230 AOM-231 AOM-239 AOM-243 AOM-256 AOM-242 AOM-263 AOM-264 SQL function role alias join rollback retract supersed Obsidian partition 'Ontology Anything' 1.6 'Meta Ontology Lean' diagnostic schema; do
  printf '%s\n' "$notes" | grep -Fiq "$item" || { echo "Missing: $item"; exit 1; }
done
touch "$marker"
echo 'v0.9.0 게시 후 검사 네 가지를 통과했습니다.'
