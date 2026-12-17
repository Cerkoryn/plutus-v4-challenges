#!/usr/bin/env bash
# Download and SHA-256 verify the official prebuilt `cb` binary (cb-v0.6.4)
# from Ryun1/auto-research-challenge-builder into .toolchain/bin/cb.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEST_DIR="$ROOT/.toolchain/bin"
DEST="$DEST_DIR/cb"

CB_TAG="cb-v0.6.4"
ASSET="cb-x86_64-unknown-linux-gnu"
EXPECTED_SHA256="6a902a399f7ff39561c65b247456f8cd40416af5cc83dd943f95f3b5b8cfe009"
URL="https://github.com/Ryun1/auto-research-challenge-builder/releases/download/${CB_TAG}/${ASSET}"

if [[ -x "$DEST" ]]; then
    got="$(sha256sum "$DEST" | awk '{print $1}')"
    if [[ "$got" == "$EXPECTED_SHA256" ]]; then
        echo "cb already installed and verified ($CB_TAG): $DEST"
        "$DEST" --version
        exit 0
    fi
fi

mkdir -p "$DEST_DIR"
tmp="$(mktemp "$DEST_DIR/cb.XXXXXX")"
trap 'rm -f -- "$tmp"' EXIT

echo "Downloading $CB_TAG ($ASSET)..."
curl -fSL -m 60 "$URL" -o "$tmp"
got="$(sha256sum "$tmp" | awk '{print $1}')"
if [[ "$got" != "$EXPECTED_SHA256" ]]; then
    echo "SHA-256 mismatch for $ASSET: got $got, expected $EXPECTED_SHA256" >&2
    exit 1
fi
chmod 755 "$tmp"
mv "$tmp" "$DEST"
echo "Installed verified cb ($CB_TAG) at $DEST"
"$DEST" --version
