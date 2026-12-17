# Working on `plutus-v4-value-builtins`

Your goal is to maximise **`speedup = reference_instructions / candidate_instructions`**
(Callgrind `Ir`, RTS `-V0`) on `PlutusCore.Value` and `PlutusCore.Arrays`
without failing verification, breaking any `Value` invariant, violating the
Haskell source policy, or regressing paired native wall time below `0.92x`.

## Editable surface (`[paths]` + `[haskell]`)

Only the two files under `candidate/` (frozen to match `baseline/`) may be modified:
1. `candidate/plutus-core/src/PlutusCore/Value.hs`
2. `candidate/plutus-core/src/PlutusCore/Arrays.hs`

All exported types and functions of `PlutusCore.Value` (including `unpack`,
`pack`, `totalSize`, `maxInnerSize`, `negativeAmounts`, `negativesByPolicy`,
`CBOR.Serialise`, `Flat.Flat`, `NFData`, `Eq`, `Show`, `Hashable`, `Pretty`)
and `PlutusCore.Arrays` (`multiIndexArray`, `maximumIndexCount`) must keep
exact behavioural parity with the pinned baseline.

`Value`'s data constructor is **not** exported—you may optimize existing
functions in place or redesign `Value`'s internal representation, provided
every exported function (including `unpack` and `negativesByPolicy`) stays fast
and semantically identical and no extra thunks remain after `rnf`.

## High-leverage hotspots in baseline (`3aa9fa5`)

1. **`unionValue`** (`+33%/+25%` CPU, `+38%` mem slope in PV12):
   Currently merges maps with `M.mergeA` and then calls `pack'`, which walks
   the entire merged outer map again in `sizeCaches`, walks *every* inner map
   again in `Map.mapMaybe nonZeroNegatives`, and folds `negs` again. Fuse
   merging with size/negative bookkeeping—and reuse unchanged inner-map sizes
   and negative counts for policies present on only one side!
2. **`insertCoin` / `deleteCoin`** (`+64%` CPU slope, `+29%` mem slope):
   Avoid allocating intermediate `(k ..., k ..., quantity ...)` 3-tuples,
   redundant `Map.alterF` closures, and separate outer-map traversals when
   updating `outer` and `negs`. Consider storing per-policy negative count
   alongside the inner map (or specialized strict workers) if `unpack` and
   `negativesByPolicy` stay fast.
3. **`unValueData` / `buildValueWith`** (`+34%` CPU, `+1300%` mem intercept, `+64%` mem slope):
   Eliminate intermediate `(K, Quantity)` / `(K, Map K Quantity)` tuple & list
   churn, `Maybe K` wrapping in `goOuter`/`goInner`, and `IntMap.alter` closure
   allocation on every currency.
4. **`scaleValue`** (`+38%` CPU, `+38%` mem slope):
   Replace monadic `traverse (traverse goScale)` over `BuiltinResult` with a
   strict worker; when `c < 0`, avoid unnecessary work in `flipNegatives` and
   avoid re-traversing when `neg == 0` vs `neg == size`.
5. **`keepPolicies` / `dropPolicies`** (Batch 7):
   `keepPolicies` currently does 4 passes (`foldl'`, `Map.intersection`,
   `foldl' (+)`, `sizeCaches`). Accumulate `outer'`, `sizes`, `total`, `neg`,
   and `negs'` in a single pass while keeping $O(p \log m)$ complexity.
6. **`multiIndexArray`** (Batch 7, `Arrays.hs`):
   Replace `(x :) <$> go (n + 1) is` with a strict accumulator / direct worker
   and `Int` bounds check to avoid per-element `BuiltinResult` fmap allocation
   and `Integer` conversions (while still rejecting negative, out-of-bounds,
   and `> 1024` indices with identical pass/fail semantics). Note that the
   scored workload includes `GHC.Compact` scattered index lists mirroring
   upstream `Benchmarks/Arrays.hs` (`Note [Scattered index lists]`), so keep
   the list walk tight and cache-friendly.
7. **Lovelace-only fast paths (CIP-0168 "A Note on Lovelace")**:
   The scored workload guarantees realistic lovelace-bearing UTxOs and exercises
   `lookupCoin "" ""`, `dropPolicies [""]`, `insertCoin "" "" ...`, and
   `keepPolicies ["", pol]`. Because `Value`'s constructor is unexported, you
   may also evaluate storing lovelace (`""`) in a dedicated strict field
   outside the outer map (mirroring ledger's `MultiAssetValue`), provided
   `unpack`, `pack`, `totalSize`, `maxInnerSize`, `negativeAmounts`,
   `negativesByPolicy`, `CBOR`, and `Flat` stay fast and exact.

## Hard rules

- **Policy (`haskellpolicy.rs`)**: no `foreign`, no TH/`QuasiQuotes`, no new
  CPP, no `System.IO`/`GHC.Prim`/`GHC.Exts`, no new `MagicHash`/`UnboxedTuples`,
  and no increase in any identifier containing `unsafe` (including `UnsafeK`,
  `UnsafeQuantity`, `unsafeIndex`, `unsafeAddQuantity`).
- **Strictness**: `harness/src/HeapWalk.hs` inspects GHC heap closures after
  `rnf`. Keep fields strict and unpacked; never weaken `NFData`.
- **Asymptotics**: preserve $O(\log \max(m,k))$ for `insertCoin`/`lookupCoin`
  and $O(p \log m)$ for `keepPolicies`/`dropPolicies`.
