#!/usr/bin/env bash
# Build Cardano-required C libraries (libsecp256k1 with Schnorr + libblst >= 0.3.14)
# locally into .toolchain/local with ZERO sudo and ZERO system pollution.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PREFIX="$ROOT/.toolchain/local"
BUILD_ROOT="$ROOT/.toolchain/build"
JOBS="$(nproc 2>/dev/null || echo 4)"

SECP_TAG="v0.6.0"
BLST_TAG="v0.3.14"

export PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig:${PKG_CONFIG_PATH:-}"

mkdir -p "$PREFIX/lib/pkgconfig" "$PREFIX/include" "$BUILD_ROOT"

if pkg-config --exists libsecp256k1 2>/dev/null; then
    echo "libsecp256k1 already available: $(pkg-config --modversion libsecp256k1)"
else
    echo "Building bitcoin-core/secp256k1 ($SECP_TAG) -> $PREFIX..."
    secp_dir="$BUILD_ROOT/secp256k1-$SECP_TAG"
    rm -rf "$secp_dir"
    git clone -q --depth 1 --branch "$SECP_TAG" https://github.com/bitcoin-core/secp256k1.git "$secp_dir"
    (
        cd "$secp_dir"
        ./autogen.sh >/dev/null
        ./configure --prefix="$PREFIX" --enable-module-schnorrsig --enable-experimental --disable-tests --disable-exhaustive-tests --disable-benchmark >/dev/null
        make -j"$JOBS" >/dev/null
        make install >/dev/null
    )
    rm -rf "$secp_dir"
    echo "Installed libsecp256k1 $(pkg-config --modversion libsecp256k1)"
fi

if pkg-config --exists 'libblst >= 0.3.14' 2>/dev/null; then
    echo "libblst already available: $(pkg-config --modversion libblst)"
else
    echo "Building supranational/blst ($BLST_TAG) -> $PREFIX..."
    blst_dir="$BUILD_ROOT/blst-$BLST_TAG"
    rm -rf "$blst_dir"
    git clone -q --depth 1 --branch "$BLST_TAG" https://github.com/supranational/blst.git "$blst_dir"
    (
        cd "$blst_dir"
        ./build.sh -shared >/dev/null
        cp libblst.a libblst.so "$PREFIX/lib/"
        cp bindings/blst.h bindings/blst_aux.h "$PREFIX/include/"
        cat > "$PREFIX/lib/pkgconfig/libblst.pc" <<EOF
prefix=$PREFIX
exec_prefix=\${prefix}
libdir=\${exec_prefix}/lib
includedir=\${prefix}/include

Name: libblst
Description: Multilingual BLS12-381 signature library
URL: https://github.com/supranational/blst
Version: 0.3.14
Cflags: -I\${includedir}
Libs: -L\${libdir} -lblst
EOF
    )
    rm -rf "$blst_dir"
    echo "Installed libblst $(pkg-config --modversion libblst)"
fi

echo "Cardano C libraries ready:"
pkg-config --modversion libsodium libsecp256k1 libblst
