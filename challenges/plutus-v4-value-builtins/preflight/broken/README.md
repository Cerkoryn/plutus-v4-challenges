# Preflight broken variants (`plutus-v4-value-builtins`)

Every directory under `preflight/broken/` preserves the exact frozen 2-file set of `baseline/`, passes `cb`'s Haskell source policy, compiles cleanly under GHC 9.6.7, and MUST be rejected by `./verifier/run`:

- **`off-by-one/`**: skips updating `negativeAmounts` / `negativesByPolicy` on negative insertions/scales; caught by bookkeeping invariants and `chainNegFilter`.
- **`partial/`**: relaxes canonicality checks in `unValueData`; caught by non-canonical mutant rejection parity.
- **`constant/`**: returns `empty` from `unionValue`; caught by reference digest parity.
- **`lazy-thunk/`**: defines a trivial `NFData Value` (`rnf _ = ()`) with lazy `Value` fields; caught by `harness/src/HeapWalk.hs`.

Policy-violation fixtures (e.g. `unsafe_import`) live in `tests/fixtures/` so `cb preflight` only builds policy-clean broken candidates here.
