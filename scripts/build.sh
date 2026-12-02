#!/usr/bin/env bash
# Build dist/ztp.pyz (or the path given as $1). Needs only python3.
set -euo pipefail
cd "$(dirname "$0")/.."
out="${1:-dist/ztp.pyz}"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
cp -r src/ztp "$tmp/ztp"
find "$tmp" -name __pycache__ -type d -prune -exec rm -rf {} +
mkdir -p "$(dirname "$out")"
python3 -m zipapp "$tmp" -m "ztp.cli:main" -p "/usr/bin/env python3" -o "$out"
chmod +x "$out"
echo "built $out"
