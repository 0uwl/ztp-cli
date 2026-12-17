#!/usr/bin/env bash
# Build static release binaries: dist/ztp-linux-amd64, dist/ztp-linux-arm64 and dist/SHA256SUMS.
# With an argument, build only for the host platform, to that path: scripts/build.sh ./ztp
# The version comes from $VERSION (a leading "v" is dropped), else the default in internal/cli.
set -euo pipefail
cd "$(dirname "$0")/.."
ldflags="-s -w"
if [[ -n "${VERSION:-}" ]]; then
  ldflags+=" -X github.com/0uwl/ztp-cli/internal/cli.Version=${VERSION#v}"
fi
build() { CGO_ENABLED=0 go build -trimpath -ldflags "$ldflags" -o "$1" ./cmd/ztp; echo "built $1"; }

if [[ $# -gt 0 ]]; then
  build "$1"
  exit 0
fi
mkdir -p dist
for arch in amd64 arm64; do
  GOOS=linux GOARCH=$arch build "dist/ztp-linux-$arch"
done
(cd dist && sha256sum ztp-linux-amd64 ztp-linux-arm64 > SHA256SUMS)
echo "wrote dist/SHA256SUMS"
