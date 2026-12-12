#!/bin/bash
# Mirror docs/Parallel_*.md into the GitHub wiki repository.
# Enable the wiki on GitHub and create any first page once, then:
#   wiki/sync_wiki.sh git@github.com:supercrossed/u1-klipper-parallel.wiki.git
set -e
URL=${1:?wiki git url}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
TMP=$(mktemp -d)
git clone -q "$URL" "$TMP"
cp "$ROOT"/docs/Parallel_*.md "$TMP/"
cp "$ROOT/wiki/Home.md" "$TMP/Home.md"
# Wiki links: drop the .md suffix
sed -i -E 's/\]\((Parallel_[A-Za-z_]+)\.md\)/](\1)/g' "$TMP"/*.md
cd "$TMP" && git add -A && git commit -qm "Sync docs" && git push -q
echo "wiki updated"
