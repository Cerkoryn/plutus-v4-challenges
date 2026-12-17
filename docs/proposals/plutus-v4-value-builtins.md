# Challenge proposal: Faster Plutus V4 `Value` and Batch 7 builtins (`plutus-core`, Haskell)

### The problem

In the proposed Plutus V4 / Dijkstra (PV12) cost-model update (`IntersectMBO/plutus` `builtinCostModelE.json` vs. live Conway mainnet PV11.0 parameters), **14 of 15 re-priced parameters** for four existing PV11 `BuiltinValue` builtins move *up*:

| Builtin | Parameter | Mainnet (PV11) | Proposed (PV12 / V4) | Change |
| :--- | :--- | ---: | ---: | ---: |
| `insertCoin` | CPU intercept / slope | 356,924 / 18,413 | 390,841 / 30,257 | +9.5% / **+64%** |
| `insertCoin` | Memory intercept / slope | 45 / 21 | 47 / 27 | +4% / **+29%** |
| `unionValue` | CPU `c10` / `c01` / `c11` | 172,116 / 183,150 / 6 | 228,052 / 228,052 / 3 | **+33%** / **+25%** / −50% |
| `unionValue` | Memory intercept / slope | 24 / 21 | 26 / 29 | +8% / **+38%** |
| `unValueData` | CPU `c1` | 95,933 | 128,595 | **+34%** |
| `unValueData` | Memory intercept / slope | 1 / 11 | 14 / 18 | **+1300%** / **+64%** |
| `scaleValue` | CPU slope | 277,577 | 383,231 | **+38%** |
| `scaleValue` | Memory intercept / slope | 12 / 21 | 14 / 29 | +17% / **+38%** |

Alongside these regressions, 19 new parameters price the five Batch 7 builtins (`multiIndexArray` [CIP-0156], `assetCount`, `policies`, `keepPolicies`, `dropPolicies` [CIP-0168]), bringing Plutus V3 and Plutus V4 to 369 parameters.

The regressions have a concrete, fixable cause in `plutus-core/plutus-core/src/PlutusCore/Value.hs`:
- Upstream PRs `#7926` and `#7954` added a fifth cached field (`!(Map K Int)` tracking per-policy negative counts) to `Value` so `keepPolicies` and `dropPolicies` run in $O(p \log m)$ without recounting remaining policies.
- Maintaining that cache made the hot PV11 mutators slower:
  - `unionValue` calls `pack'` on the merged `NestedMap`, performing extra full-map passes (`sizeCaches`, `Map.mapMaybe nonZeroNegatives` scanning every inner map, and `Map.foldl' (+) 0`) instead of fusing metadata computation or reusing unchanged subtrees.
  - `insertCoin` and `deleteCoin` perform redundant allocations, separate `Map.alterF` + `bumpNegative`/`dropNegative` outer-map lookups, and `IntMap.alter` bucket updates.
  - `unValueData` / `buildValueWith` allocates intermediate lists and `Maybe` wrappers while updating both `sizes` and `negs`, driving its memory intercept from `1` to `14` and slope from `11` to `18`.
  - `scaleValue` traverses the nested map inside `BuiltinResult` (`traverse (traverse goScale)`) and runs a separate `M.merge` (`flipNegatives`) for negative scalars.
  - `keepPolicies` performs four separate traversals over kept policies (`foldl'`, `Map.intersection`, `foldl' (+)`, `sizeCaches`).
  - `PlutusCore/Arrays.hs` (`multiIndexArray`) builds its result with non-tail-recursive monadic `(x :) <$> go (n + 1) is` and `Integer`/`Int` conversions on every index.

Because Plutus cost models are refitted from Haskell `budgeting-bench` (`models.R`) timings (`1 ExCPU = 1 ps` on the reference machine), speeding up `PlutusCore/Value.hs` and `PlutusCore/Arrays.hs` creates the measured headroom needed for upstream recalibration and governance enactment of lower PV12/V4 costs—without altering semantics or weakening any invariant. (Note: Callgrind `Ir` reductions must still be validated via upstream `budgeting-bench`/`models.R` and enacted on-chain before user fees drop, and ExMem adjustments require separate `ExMemoryUsage` review.)

### The score

**`speedup = reference_instructions / candidate_instructions`** (higher is better; minimum improvement `100` bips = `1%`), measured as deterministic Valgrind Callgrind instruction count (`Ir`) with GHC's RTS timer disabled (`-V0`), subtracting the `0`-pass workload-loading overhead:

$$\text{Ir}_{\text{net}} = \text{Ir}(\text{reps}=20) - \text{Ir}(\text{reps}=0)$$

- `Main.hs` runs `performMajorGC` right after workload loading (eliminating `loadWorkload` GC-phase aliasing) and forces `OutValue` to WHNF (matching the real CEK machine rather than $O(n)$ `Generic NFData` traversal; `HeapWalk` directly inspects WHNF closures for lazy thunks).

- The scored workload is generated deterministically from `CB_SEED` (salted after build) and exercises all 12 builtins (`insertCoin`, `unionValue`, `unValueData`, `scaleValue`, `keepPolicies`, `dropPolicies`, `policies`, `assetCount`, `lookupCoin`, `valueContains`, `valueData`, `multiIndexArray`), weighted toward the four regressed PV11 builtins (`insertCoin`, `unionValue`, `unValueData`, `scaleValue`), Batch 7 (`keepPolicies`, `dropPolicies`, `policies`, `multiIndexArray` including `GHC.Compact` scattered index lists mirroring `Benchmarks/Arrays.hs`), and CIP-0168 lovelace-only UTxO operations (`lookupCoin "" ""`, `dropPolicies [""]`, `insertCoin "" "" ...`).
- **Paired wall-time guard**: 4 mirrored BCCB/CBBC native timing blocks (`max_dispersion = 0.08`) reject any candidate whose native wall-time speedup drops below `0.92` (preventing instruction-count tricks that hurt cache locality or branch prediction) or whose dispersion exceeds `8%` across 3 attempts (`infra_failed`).
- Optional aggregate per-builtin instruction ratios (`CB_PER_BUILTIN=1`, without separate per-size buckets) can be enabled during triage so improvements on specific builtins (`insertCoin`, `unionValue`, `unValueData`, `scaleValue`, etc.) remain transparent.

### How a submission is checked

Submissions edit only `candidate/` (`[paths] editable = ["candidate/"]`, frozen to the two files `plutus-core/src/PlutusCore/Value.hs` and `plutus-core/src/PlutusCore/Arrays.hs` matching `baseline/`, just like `ledger-cbor` because `cb` requires `[paths]` for `[haskell]` policy enforcement; `PlutusCore/Default/Builtins.hs`, `.cabal` files, and costing functions are frozen). Every submission must pass four gates:

1. **Haskell source policy (`[haskell]` / `haskellpolicy.rs`)**: allowlist of safe pragmas, safe extensions, and safe/baseline imports diffed per file against `baseline/`. No `foreign`, no Template Haskell / `QuasiQuotes`, no new CPP directives, no `System.IO`/`GHC.Prim`/`GHC.Exts`, and no increase in any `unsafe*` identifier count (`UnsafeK`, `UnsafeQuantity`, `unsafeIndex`, etc. are bounded by baseline counts).
2. **Build sandbox (`[build_sandbox]`)**: offline `cabal build --offline` in a read-only sandbox with no network access and throwaway cache overlay; only `.bin/candidate` is emitted.
3. **Reference parity + bookkeeping invariants (`verifier/run`)**: runs `.bin/reference` and `.bin/candidate` on the `CB_SEED`-salted verify + score workloads and asserts exact agreement on:
   - Canonical output digest (`toList`, `lookupCoin`, `policies`, `totalSize`, `valueContains`, `valueData`, `multiIndexArray` outputs).
   - **All internal bookkeeping accessors**: `totalSize`, `maxInnerSize`, `negativeAmounts`, and `negativesByPolicy`, plus independent recomputation from `unpack` (no empty inner maps, no zero quantities, exact negative-count agreement).
   - **CBOR and Flat round-trip parity** (`Codec.Serialise`, `PlutusCore.Flat`).
   - **Accept/reject parity on adversarial & boundary inputs**: non-canonical `unValueData` (unsorted/duplicate currencies or tokens, empty inner maps, zero quantities, wrong `Data` constructors), signed 128-bit `Quantity` boundaries (`-2^127`, `2^127 - 1`, overflow in `insertCoin`/`unionValue`/`scaleValue`/`unValueData`), `maxKeyLen = 32` vs 33-byte keys, `policyFilterMaxIds = 256` vs 257 policy ids (including duplicates and >32B ids), `maximumIndexCount = 1024` vs 1025 array indices, negative/out-of-bounds array indices, and `valueDataMaxSize = 40_000`.
4. **Judge-owned heap walk (`harness/HeapWalk.hs`)**: after forcing each timed result with `rnf`, walks GHC heap closures directly via `GHC.Exts.Heap` (without trusting candidate `NFData` instances) and rejects any candidate leaving more unevaluated thunks or function closures than the reference.
5. **Upstream tests on promotion**: `cabal test plutus-core:test:plutus-core-test` (including `Value.Spec`) runs on promotion when `CB_UPSTREAM_TESTS=1`.

### The starting point

- Pinned upstream commit: [`IntersectMBO/plutus` @ `3aa9fa516d6a741bd9cf4eb286120101e9780160`](https://github.com/IntersectMBO/plutus/tree/3aa9fa516d6a741bd9cf4eb286120101e9780160) (2026-12-17, Apache-2.0).
- Editable baseline files (31.3 KB total):
  - [`plutus-core/plutus-core/src/PlutusCore/Value.hs`](https://github.com/IntersectMBO/plutus/blob/3aa9fa516d6a741bd9cf4eb286120101e9780160/plutus-core/plutus-core/src/PlutusCore/Value.hs)
  - [`plutus-core/plutus-core/src/PlutusCore/Arrays.hs`](https://github.com/IntersectMBO/plutus/blob/3aa9fa516d6a741bd9cf4eb286120101e9780160/plutus-core/plutus-core/src/PlutusCore/Arrays.hs)
- Because `Value`'s data constructor is not exported, candidates may both optimize the existing algorithms (e.g., fusing `unionValue` and `pack'`, single-pass `keepPolicies`, direct strict recursion in `scaleValue` and `buildValueWith`, eliminating redundant `Map` lookups and `IntMap` updates, tail/strict accumulation in `multiIndexArray`) and redesign `Value`'s internal representation while preserving the full exported API of `PlutusCore.Value`.

### Links and context

- **Upstream Plutus V4 / PV12 Cost Model**: [`IntersectMBO/plutus` `plutus-core/cost-model/data/builtinCostModelE.json`](https://github.com/IntersectMBO/plutus/blob/3aa9fa516d6a741bd9cf4eb286120101e9780160/plutus-core/cost-model/data/builtinCostModelE.json) (used by `DefaultFunSemanticsVariantG` for Plutus V3/V4 at Dijkstra PV12) compared against live mainnet PV11 protocol parameters.
- **Interactive Cost-Model Visualizer**: [plutus.cardano.intersectmbo.org/cost-models/unvaluedata/index.html](https://plutus.cardano.intersectmbo.org/cost-models/unvaluedata/index.html) (and sibling pages for all `Value` / `Array` builtins, loading `benching-conway.csv` + `builtinCostModelE.json`).
- **Upstream PRs behind the regression & calibration**:
  - `IntersectMBO/plutus#7926` & `#7954` (added per-policy negative count cache `!(Map K Int)` for $O(p \log m)$ `keepPolicies`/`dropPolicies`).
  - `IntersectMBO/plutus#8052` (symmetric recalibration of `unionValue`; worst predicted/measured ratio reduced from 4.85× to 3.95×).
- **CIPs**:
  - [CIP-0153](https://cips.cardano.org/cip/CIP-0153): Plutus Core `BuiltinValue` (PV11).
  - [CIP-0156](https://cips.cardano.org/cip/CIP-0156): `multiIndexArray` and array builtins (Batch 7).
  - [CIP-0168](https://cips.cardano.org/cip/CIP-0168): `assetCount`, `policies`, `keepPolicies`, `dropPolicies` (Batch 7).
- **Precedent in `improve.blue`**: `challenges/ledger-cbor` (Haskell + Callgrind `Ir` + paired BCCB/CBBC wall-time guard + `HeapWalk.hs` + `haskellpolicy.rs` + `[build_sandbox]`).
