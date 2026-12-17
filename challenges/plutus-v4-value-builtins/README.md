# plutus-v4-value-builtins: faster Plutus V4 `Value` and Batch 7 builtins

Make [`PlutusCore.Value`](baseline/plutus-core/src/PlutusCore/Value.hs) and
[`PlutusCore.Arrays`](baseline/plutus-core/src/PlutusCore/Arrays.hs) (pinned to
`IntersectMBO/plutus` @ `3aa9fa516d6a741bd9cf4eb286120101e9780160`) execute in
fewer Callgrind CPU instructions—without weakening any invariant, changing
canonicality/bounds rejections, or regressing native wall time.

Status: **draft**.

## Background

Comparing live Conway mainnet PV11 parameters against upstream
`IntersectMBO/plutus` `builtinCostModelE.json`, 14 of 15 re-priced
parameters for four PV11 `BuiltinValue` builtins increased relative to Conway
mainnet (`insertCoin` CPU slope +64%, `scaleValue` +38%, `unValueData` +34% and
memory intercept `1 -> 14`, `unionValue` +33%/+25%), alongside 19 new parameters
for Batch 7 (`multiIndexArray`, `assetCount`, `policies`, `keepPolicies`,
`dropPolicies`). Upstream PRs `#7926`/`#7954` added `!(Map K Int)`
(`negativesByPolicy`) to `Value` for $O(p \log m)$ policy filtering; maintaining
that cache slowed the mutators and raised refitted `builtinCostModelE.json`
defaults (the proposed PV12 / Plutus V4 `Variant G` cost model, mapping across
V1/V2 = 351 and V3/V4 = 369 params; deployed PV11 mainnet currently carries
332/332/350 params with 15 differing existing `Value` coefficients).

### Upstream Cost-Model & CIP Alignment

Aligned directly with the Plutus team's cost-model artifacts (`builtinCostModelE.json`,
`benching-conway.csv`, `plutus.cardano.intersectmbo.org/cost-models/`, CIP-0153, and CIP-0168):
- **Why `unValueData` & Value mutators jumped**: `Benchmarks/Values.hs` negates every entry during `UnValueData`/`InsertCoin` benchmarking so decoding and mutation exercise `negativesByPolicy` precomputation for `keepPolicies`/`dropPolicies` and `valueContains`. Making `Value` bookkeeping faster attacks this regression directly at the Haskell implementation layer. (In `benching-conway.csv`, nontrivial `UnValueData` samples run 22.5%–44.3% below prediction—primarily because the raw quadratic term `c2 ≈ 0.263 ps` rounds upward to `1 ps`, alongside `models.R`'s `unValueDataModel` omitting `discard.overhead()`.)
- **CIP-0168 "A Note on Lovelace"**: CIP-0168 deliberately leaves `withoutLovelace` undefined in terms of `dropPolicies [""]` or `insertCoin "" "" 0` because general worst-case costing would lose $O(1)$ behavior, recommending instead that implementations store lovelace (`""`) outside the outer map in a separate field. Because `Value`'s constructor is not exported, candidates may explore separate-lovelace representations while preserving all exported accessors (`unpack`, `totalSize`, `maxInnerSize`, `negativeAmounts`, `negativesByPolicy`, `CBOR`, `Flat`). The scored workload includes dedicated nonnegative lovelace-bearing UTxOs (`{b"": lovelace}` plus guaranteed protocol-policy hits) exercising `lookupCoin "" ""`, `dropPolicies [""]`, `insertCoin "" "" ...`, and `keepPolicies ["", protoPol]`.
- **GHC cache realism for `multiIndexArray` (`Note [Scattered index lists]`)**: Upstream `Benchmarks/Arrays.hs` scatters index cons cells across a `GHC.Compact` region with variable-stride 256-byte spacers (averaging ~4 KiB/gap) to expose GHC heap/cache misses behind the `quadratic_in_y` fit (capped at 1,024 indices). Our harness (`harness/src/Workload.hs`) mirrors this with `OP multiIndexArrayScattered` built inside `GHC.Compact` during IO load, so local optimizations match real scattered-heap performance.

| Path | Role |
|---|---|
| `candidate/plutus-core/src/PlutusCore/{Value,Arrays}.hs` | **Editable**: same 2-file set as `baseline/` (checked by `[haskell]` policy) |
| `baseline/plutus-core/src/PlutusCore/{Value,Arrays}.hs` | Frozen upstream baseline (`IntersectMBO/plutus` @ `3aa9fa5`) |
| `cost-model/{builtinCostModelE,cekMachineCostsE}.json` | Pinned upstream Plutus V4 (`Variant G`) cost model JSONs (byte-identical to `master`) |
| `packages.txt` | Upstream package path (`plutus-core`) |
| `setup.sh` / `build.sh` | Clones upstream `plutus`, builds `.bin/reference` and offline `.bin/candidate` |
| `harness/` | Judge-owned Haskell harness (`digest`, `nf`, `bench`) + `HeapWalk.hs` |
| `verifier/policy_check.py` | Local Python mirror of `cb`'s `haskellpolicy.rs` allowlist |
| `verifier/judge.py` | Salted workload generator, parity/bookkeeping/HeapWalk verifier, Callgrind + BCCB/CBBC scorer |
| `verifier/run`, `bench/run` | Judge entrypoints (exit `0`/`1`/`2` + JSON) |
| `preflight/broken/` | 4 deliberately broken variants proving verifier & policy coverage |
| `tests/test_harness.py` | Local Python unit tests (runs with `CB_MOCK=1`, no GHC/Valgrind required) |

## Verification & Scoring

- **Policy**: `verifier/policy_check.py` (and `cb`'s `haskellpolicy.rs`) checks
  every edit against `baseline/`: safe pragmas/extensions/imports only, no FFI,
  no TH/`QuasiQuotes`, no new CPP, no increase in per-identifier `unsafe*` counts.
- **Verify (`./verifier/run`)**: runs `.bin/reference` and `.bin/candidate` on
  `CB_SEED`-salted workloads covering all 12 builtins, checking output digests,
  all 5 `Value` bookkeeping invariants (`unpack`, `totalSize`, `maxInnerSize`,
  `negativeAmounts`, `negativesByPolicy`), CBOR/Flat + `valueData` round-trips,
  adversarial/boundary reject parity (non-canonical `unValueData`, 128-bit
  overflow, `maxKeyLen = 32`, `policyFilterMaxIds = 256`,
  `maximumIndexCount = 1024`), and `HeapWalk.hs` thunk checks.
- **Score (`./bench/run`)**: deterministic Callgrind instruction speedup
  `speedup = ref_ir / cand_ir` (`reps=20` minus `reps=0`, `performMajorGC`
  before timing so `loadWorkload` GC phase cannot alias results, `OutValue`
  forced to WHNF matching the real CEK machine, RTS `-V0`,
  `min_improvement_bips = 100`), guarded by 4 mirrored BCCB/CBBC native
  wall-time blocks (`wall_speedup >= 0.92`, `max_dispersion <= 0.08`).

## Quick Local Check (without GHC/Valgrind)

```bash
cd challenges/plutus-v4-value-builtins
python3 -m unittest discover -s tests -v
CB_MOCK=1 CB_SEED=42 ./verifier/run
CB_MOCK=1 CB_SEED=42 ./bench/run
```

## Full Linux Check (GHC 9.6.7 + Cabal + Valgrind)

```bash
cd challenges/plutus-v4-value-builtins
./setup.sh                  # clones IntersectMBO/plutus @ 3aa9fa5 and builds .bin/reference
./build.sh                  # policy check + offline cabal build of .bin/candidate
CB_SEED=1 ./verifier/run    # prints {"ok": true, ...}
CB_SEED=1 ./bench/run       # prints {"metrics": {"speedup": ..., ...}}
```

See [PROMPT.md](PROMPT.md) for optimization ideas and [SUBMITTING.md](SUBMITTING.md) for submission instructions.
