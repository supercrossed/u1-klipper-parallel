#!/bin/bash
# Copy docs/Parallel_*.md into the GitHub wiki.
#
# Once: open the Wiki tab on GitHub and save any first page.  Then:
#   wiki/sync_wiki.sh https://github.com/supercrossed/u1-klipper-parallel.wiki.git
set -euo pipefail
URL=${1:?usage: $0 <wiki git url>}
REPO=${URL%.wiki.git}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
git clone -q "$URL" "$TMP/wiki"
cd "$TMP/wiki"
cp "$ROOT"/docs/Parallel_*.md "$ROOT/wiki/Home.md" .
# Page links lose the .md suffix, links to files point to the repository
sed -i -E \
    -e 's/\]\((\.\.\/docs\/)?(Parallel_[A-Za-z_0-9]+)\.md(#[^)]*)?\)/](\2\3)/g' \
    -e "s|\]\(\.\./([^)]*)\)|](${REPO}/blob/main/\1)|g" \
    Home.md Parallel_*.md
git add -A
if git diff --cached --quiet; then
    echo "wiki is up to date"
    exit 0
fi
git commit -qm "Sync with docs/"
git push -q
echo "wiki updated"
