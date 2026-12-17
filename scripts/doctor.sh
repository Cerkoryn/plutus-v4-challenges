#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
echo "=== PlutusV4Optimizer Toolchain Doctor ==="
echo "Workspace: $ROOT"
echo ""
printf "%-14s %-10s %s\n" "TOOL" "STATUS" "VERSION / PATH"
printf "%-14s %-10s %s\n" "----" "------" "--------------"
for cmd in mise uv python3 cb rustc cargo go ghcup ghc cabal valgrind podman pkg-config; do
    if p="$(command -v "$cmd" 2>/dev/null)"; then
        v="$("$cmd" --version 2>/dev/null | head -n 1 || echo "$p")"
        printf "%-14s %-10s %s\n" "$cmd" "OK" "$v"
    else
        printf "%-14s %-10s %s\n" "$cmd" "missing" "-"
    fi
done
echo ""
printf "%-14s %-10s %s\n" "C LIBRARY" "STATUS" "VERSION"
printf "%-14s %-10s %s\n" "---------" "------" "-------"
for lib in libsodium libsecp256k1 libblst gmp zlib; do
    if v="$(pkg-config --modversion "$lib" 2>/dev/null)"; then
        printf "%-14s %-10s %s\n" "$lib" "OK" "$v"
    else
        printf "%-14s %-10s %s\n" "$lib" "missing" "-"
    fi
done
echo ""
if command -v podman >/dev/null 2>&1; then
    if podman image exists plutus-v4-ci:ubuntu-24.04 2>/dev/null; then
        echo "Podman CI mirror (plutus-v4-ci:ubuntu-24.04): BUILT (ready for exact ubuntu-24.04 spikes)"
    else
        echo "Podman CI mirror (plutus-v4-ci:ubuntu-24.04): not built yet (run: mise run ci-build-image)"
    fi
fi
