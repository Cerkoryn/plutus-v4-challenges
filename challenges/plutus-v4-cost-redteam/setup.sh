#!/usr/bin/env bash
# Trusted setup for plutus-v4-cost-redteam.
# Builds pinned Haskell `uplc` (with -rtsopts so +RTS -V0 -RTS eliminates Callgrind timer jitter)
# and optional Amaru (Rust uplc-turbo) & Dingo (Go plutigo) secondary diagnostic runners.
# Submissions are Flat UPLC data only and are NEVER executed during setup.
set -euo pipefail
CDPATH='' cd -- "$(dirname -- "$0")"

fail() { printf 'setup failed: %s\n' "$*" >&2; exit 2; }

command -v python3 >/dev/null || fail "install Python 3.11+"
python3 -I -B -c 'import tomllib' || fail "install Python 3.11+"

# Always verify pinned cost-model hashes, limits, and baseline self-check first.
./verifier/run --mock baseline/program.flat.hex >/dev/null || fail "pinned cost-model hashes, limits, or baseline check failed"

if [[ ${CB_MOCK:-0} == 1 || ${1:-} == --mock ]]; then
    echo "Mock self-check passed. No native evaluators built."
    exit 0
fi

PLUTUS_SHA="3aa9fa516d6a741bd9cf4eb286120101e9780160"
AMARU_SHA="39c82af9b23e2d611f1eac4a905b5e421c755631"
DINGO_SHA="96f8c5a06a8805f73f74e9ae8d54bb2827ea0969"
EXPECTED_GHC="9.6.7"
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/plutus-v4-cost-redteam"

required() {
    for tool in "$@"; do
        command -v "$tool" >/dev/null || fail "missing $tool (install it or use ./setup.sh --mock for offline self-tests)"
    done
}

# Validate ALL primary prerequisites upfront before spending time cloning/building.
required git ghc cabal pkg-config valgrind
GHC_VER="$(ghc --numeric-version)"
if [[ "$GHC_VER" != "$EXPECTED_GHC" && "${CB_ALLOW_ANY_GHC:-0}" != 1 ]]; then
    fail "expected GHC $EXPECTED_GHC, found $GHC_VER (plutus-executables requires GHC 9.6.x; set CB_ALLOW_ANY_GHC=1 to override)"
fi
for lib in libsodium libsecp256k1 libblst; do
    pkg-config --exists "$lib" || fail "missing system library $lib (install libsodium-dev, libsecp256k1, libblst)"
done
if [[ "${CB_SECONDARY:-0}" == 1 ]]; then
    required cargo go
fi

build_haskell() (
    set -euo pipefail
    local dest="$CACHE/$PLUTUS_SHA"
    [[ ! -x "$dest/haskell" ]] || exit 0
    mkdir -p "$dest"
    local tmp
    tmp=$(mktemp -d "$dest/build.XXXXXX")
    trap 'rm -rf -- "$tmp"' EXIT
    cd "$tmp"
    git init -q
    git fetch --depth 1 https://github.com/IntersectMBO/plutus.git "$PLUTUS_SHA"
    git checkout -q --detach FETCH_HEAD
    [[ "$(git rev-parse HEAD)" == "$PLUTUS_SHA" ]] || fail "wrong IntersectMBO/plutus revision"

    # Line-oriented stanza rewrite: drop unrelated workspace packages and R/Coq deps,
    # keep CHaP, index-state, constraints, and build plutus-executables with -rtsopts.
    python3 - "$tmp" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
lines = (p / "cabal.project").read_text(encoding="utf-8").splitlines(keepends=True)
stanzas, cur = [], []
for ln in lines:
    is_top = bool(ln) and not ln[0].isspace() and not ln.startswith("--")
    if is_top and cur:
        stanzas.append(cur); cur = [ln]
    else:
        cur.append(ln)
if cur:
    stanzas.append(cur)
kept = []
for st in stanzas:
    block = "".join(st)
    head = next((l.strip() for l in st if l.strip() and not l.lstrip().startswith("--")), "")
    if head.startswith("packages:"):
        continue
    if head.startswith("source-repository-package") and ("jaccokrijnen/plutus-cert" in block or "tweag/HaskellR" in block):
        continue
    if head == "tests: true":
        kept.append("tests: false\n"); continue
    if head == "benchmarks: true":
        kept.append("benchmarks: false\n"); continue
    if head == "package plutus-core" and "+with-inline-r" in block:
        kept.append("package plutus-core\n  flags: -with-inline-r -with-cert\n\n"); continue
    kept.append(block)
cleaned = "".join(kept)
for needle in ("cardano-haskell-packages", "index-state:", "setup.optparse-applicative"):
    assert needle in cleaned, f"missing {needle}"
header = (
    "packages:\n  plutus-core\n  plutus-tx\n  plutus-ledger-api\n  plutus-executables\n\n"
    "package plutus-executables\n  ghc-options: -rtsopts\n\n"
)
(p / "cabal.project.uplc").write_text(header + cleaned, encoding="utf-8")
PY

    cabal update -v0 || true
    cabal build -v1 --project-file=cabal.project.uplc plutus-executables:exe:uplc
    cp "$(cabal list-bin --project-file=cabal.project.uplc plutus-executables:exe:uplc)" "$tmp/haskell"
    chmod 755 "$tmp/haskell"
    mv "$tmp/haskell" "$dest/haskell"
)

build_amaru() (
    set -euo pipefail
    local dest="$CACHE/$AMARU_SHA"
    [[ ! -x "$dest/amaru" ]] || exit 0
    mkdir -p "$dest"
    local tmp
    tmp=$(mktemp -d "$dest/build.XXXXXX")
    trap 'rm -rf -- "$tmp"' EXIT
    cd "$tmp"
    git init -q
    git fetch --depth 1 https://github.com/pragma-org/uplc.git "$AMARU_SHA"
    git checkout -q --detach FETCH_HEAD
    [[ "$(git rev-parse HEAD)" == "$AMARU_SHA" ]] || fail "wrong pragma-org/uplc revision"
    mkdir -p crates/uplc/src/bin
    cat > crates/uplc/src/bin/redteam.rs <<'RS'
use amaru_uplc::{
    arena::Arena, binder::DeBruijn, constant::Constant, flat,
    machine::{ExBudget, PlutusVersion}, term::Term,
};
use std::time::Instant;

fn main() {
    let mut args = std::env::args().skip(1);
    let flat_bytes = std::fs::read(args.next().expect("flat path")).expect("read flat");
    let repeats: usize = args.next().expect("repeats").parse().expect("parse repeats");
    let budget = ExBudget { cpu: 10_000_000_000, mem: 16_500_000 };
    let t0 = Instant::now();
    for _ in 0..repeats {
        // Fresh Arena per evaluation prevents cross-iteration allocation accumulation.
        let arena = Arena::new();
        let p = flat::decode::<DeBruijn>(&arena, &flat_bytes, PlutusVersion::V3, 11)
            .expect("decode flat");
        let res = p.eval_version_budget(&arena, PlutusVersion::V3, budget);
        let term = res.term.expect("eval failed");
        assert!(matches!(term, Term::Constant(Constant::Unit)), "expected unit");
    }
    let elapsed_ns = t0.elapsed().as_nanos();
    println!("{}", elapsed_ns / (repeats as u128));
}
RS
    cargo build --locked --release -p amaru-uplc --bin redteam --target-dir "$tmp/target"
    cp "$tmp/target/release/redteam" "$tmp/amaru"
    chmod 755 "$tmp/amaru"
    mv "$tmp/amaru" "$dest/amaru"
)

build_dingo() (
    set -euo pipefail
    # Keep the old V3/PV10 wrapper out of both setup and judge lookups.
    local dest="$CACHE/$DINGO_SHA/v4-pv12"
    [[ ! -x "$dest/dingo" ]] || exit 0
    mkdir -p "$dest"
    local tmp
    tmp=$(mktemp -d "$dest/build.XXXXXX")
    trap 'rm -rf -- "$tmp"' EXIT
    cd "$tmp"
    git init -q
    git fetch --depth 1 https://github.com/blinklabs-io/plutigo.git "$DINGO_SHA"
    git checkout -q --detach FETCH_HEAD
    [[ "$(git rev-parse HEAD)" == "$DINGO_SHA" ]] || fail "wrong blinklabs-io/plutigo revision"
    mkdir -p cmd/redteam
    cat > cmd/redteam/main.go <<'GO'
package main

import (
    "fmt"
    "os"
    "strconv"
    "time"

    "github.com/blinklabs-io/plutigo/cek"
    "github.com/blinklabs-io/plutigo/lang"
    "github.com/blinklabs-io/plutigo/syn"
)

func main() {
    data, err := os.ReadFile(os.Args[1])
    if err != nil { panic(err) }
    n, err := strconv.Atoi(os.Args[2])
    if err != nil || n <= 0 { panic("invalid repeats") }
    p, err := syn.Decode[syn.DeBruijn](data)
    if err != nil { panic(err) }
    // V4/PV12 enables Batch 7. This plutigo revision stops at semantics E.
    v := lang.LanguageVersionV4
    ctx := cek.NewDefaultEvalContext(v, cek.ProtoVersion{Major: 12})
    if ctx.SemanticsVariant != cek.SemanticsVariantE { panic("unexpected plutigo semantics") }
    t0 := time.Now()
    for i := 0; i < n; i++ {
        m := cek.NewMachine[syn.DeBruijn](v, 200, ctx)
        m.SetProgramVersion(p.Version)
        m.ExBudget = cek.ExBudget{Cpu: 10000000000, Mem: 16500000}
        result, err := m.Run(p.Term)
        if err != nil { panic(err) }
        c, ok := result.(*syn.Constant)
        if !ok { panic("expected constant") }
        if _, ok := c.Con.(*syn.Unit); !ok { panic("expected unit") }
    }
    fmt.Println(time.Since(t0).Nanoseconds() / int64(n))
}
GO
    go build -mod=readonly -o "$tmp/dingo" ./cmd/redteam
    chmod 755 "$tmp/dingo"
    mv "$tmp/dingo" "$dest/dingo"
)

build_haskell || fail "Haskell uplc build failed"
if [[ "${CB_SECONDARY:-0}" == 1 ]]; then
    build_amaru || fail "Amaru (uplc-turbo) build failed"
    build_dingo || fail "Dingo (plutigo) build failed"
fi

./verifier/run baseline/program.flat.hex >/dev/null || fail "native baseline verification failed"
echo "Setup complete."
