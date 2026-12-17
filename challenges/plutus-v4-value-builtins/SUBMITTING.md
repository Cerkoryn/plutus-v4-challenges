# Submitting to `plutus-v4-value-builtins`

This challenge uses `[paths]` (`editable = ["candidate/"]`) with `[haskell]`
(`src = ["plutus-core/src"]`), matching `ledger-cbor` (because `cb` requires
`[paths]` to enforce `haskellpolicy.rs`).

## 1. Edit only `candidate/`

Modify only the two existing files under `candidate/` (the file set is frozen
to match `baseline/`):
- `candidate/plutus-core/src/PlutusCore/Value.hs`
- `candidate/plutus-core/src/PlutusCore/Arrays.hs`

## 2. Check policy and tests locally

Even without GHC/Valgrind, check the Haskell source policy and harness tests:

```bash
cd challenges/plutus-v4-value-builtins
python3 verifier/policy_check.py baseline candidate plutus-core/src
python3 -m unittest discover -s tests -v
```

On a Linux machine with GHC 9.6.7, Cabal, `libsodium`, `libsecp256k1`,
`libblst`, and `valgrind`:

```bash
./setup.sh                  # first time (~20 min cold); builds .bin/reference
./build.sh                  # policy check + offline cabal rebuild (~2-4 min)
CB_SEED=1 ./verifier/run    # must print {"ok": true, ...}
CB_SEED=1 ./bench/run       # prints speedup, per-builtin Ir, and wall guard
```

To also run upstream's `plutus-core-test` suite (including `Value.Spec`):

```bash
CB_UPSTREAM_TESTS=1 ./setup.sh
CB_UPSTREAM_TESTS=1 ./build.sh
```

## 3. Open the PR

Commit only your edits inside `candidate/` (max `262144` bytes total, no added
or removed files, no symlinks) and open a pull request against `main`.

## 4. Promotion criteria

- Passes `cb gate` (`haskellpolicy.rs` + `max_bytes` + editable path check).
- Passes `build.sh` inside `[build_sandbox]` (offline, read-only filesystem).
- Passes `verifier/run` (output digests, all 5 bookkeeping invariants,
  CBOR/Flat round-trips, adversarial reject parity, and `HeapWalk`).
- Passes `bench/run` with `guard == "pass"` (`wall_speedup >= 0.92`,
  dispersion `<= 0.08`) and beats the current record by at least `1%`
  (`min_improvement_bips = 100`).
- Passes upstream `plutus-core:test:plutus-core-test` on promotion.
