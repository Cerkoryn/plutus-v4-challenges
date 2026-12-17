#!/usr/bin/env bash
# Run a command inside the rootless Podman ubuntu:24.04 CI mirror with the
# workspace and persistent Cabal/Plutus build caches mounted.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="${PLUTUS_V4_CI_IMAGE:-plutus-v4-ci:ubuntu-24.04}"

if ! podman image exists "$IMAGE" 2>/dev/null; then
    echo "CI mirror image '$IMAGE' is not built yet. Run: mise run ci-build-image" >&2
    exit 2
fi

mkdir -p "$ROOT/.cache/ci-home/.cabal" \
         "$ROOT/.cache/ci-home/.cache/cabal" \
         "$ROOT/.cache/ci-home/.local/state/cabal" \
         "$ROOT/.cache/cb-plutus-v4-value" \
         "$ROOT/.cache/plutus-v4-cost-redteam"

TTY_FLAGS=()
if [[ -t 0 && -t 1 ]]; then
    TTY_FLAGS=(-it)
fi

exec podman run --rm "${TTY_FLAGS[@]}" \
    --userns=keep-id \
    -v "$ROOT:/workspace:Z" \
    -v "$ROOT/.cache/ci-home:/home/ci:Z" \
    -v "$ROOT/.cache/cb-plutus-v4-value:/home/ci/.cache/cb-plutus-v4-value:Z" \
    -v "$ROOT/.cache/plutus-v4-cost-redteam:/home/ci/.cache/plutus-v4-cost-redteam:Z" \
    -e HOME=/home/ci \
    -e XDG_CACHE_HOME=/home/ci/.cache \
    -e CB_PLUTUS_CACHE=/home/ci/.cache/cb-plutus-v4-value \
    -w /workspace \
    "$IMAGE" "$@"
