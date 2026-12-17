# Plutus V4 Auto-Research Challenges for `improve.blue`

`improve.blue` / `auto-research-challenge-builder` (`cb`) proposals, rubric evaluations, threat models, and natively verified benchmark/verifier scaffolds pinned to [`IntersectMBO/plutus` @ `3aa9fa516d6a741bd9cf4eb286120101e9780160`](https://github.com/IntersectMBO/plutus/tree/3aa9fa516d6a741bd9cf4eb286120101e9780160) (`builtinCostModelE.json`, `cekMachineCostsE.json`, `DefaultFunSemanticsVariantG`, `Value.hs`, and `Arrays.hs`).

## Active Challenge Scaffolds

| Challenge | Family | Direction | Goal | Proposal | Rubric (`cb`) | Scaffold |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`plutus-v4-cost-redteam`** | `resource` (UPLC) | `maximise` (`haskell_ir`) | **Cost-model audit / red-team:** find standalone UPLC 1.1.0 Flat (`UnrestrictedProgram`) scripts inside study `maxTxExecutionUnits` (`10B` CPU / `16.5M` Mem) maximizing real CPU work under Plutus V4 (`Variant G` / proposed `builtinCostModelE.json`), with PV11-vs-PV12 repricing diagnostics, Linear Leios EB projections, and Amaru/Dingo timings | [Proposal](docs/proposals/plutus-v4-cost-redteam.md) | [Candidate](candidates/plutus-v4-cost-redteam.toml) | [Challenge dir](challenges/plutus-v4-cost-redteam/README.md) |
| **`plutus-v4-value-builtins`** | `perf` (Haskell) | `maximise` (`speedup`) | Speed up `PlutusCore/Value.hs` & `PlutusCore/Arrays.hs` (reversing the PV11→PV12 `insertCoin`/`unionValue`/`unValueData`/`scaleValue` regression, accelerating Batch 7 & CIP-0168 lovelace paths, with `GHC.Compact` scattered-list `multiIndexArray` workloads) | [Proposal](docs/proposals/plutus-v4-value-builtins.md) | [Candidate](candidates/plutus-v4-value-builtins.toml) | [Challenge dir](challenges/plutus-v4-value-builtins/README.md) |

## Technical Brief: Upstream Plutus V4 Cost Model & Semantics Alignment

This repository aligns directly with upstream Plutus V4 / Dijkstra (PV12) cost-model artifacts in `IntersectMBO/plutus` (`builtinCostModelE.json`, `benching-conway.csv`, [plutus.cardano.intersectmbo.org/cost-models/unvaluedata/index.html](https://plutus.cardano.intersectmbo.org/cost-models/unvaluedata/index.html), [CIP-0153](https://github.com/cardano-foundation/CIPs/tree/master/CIP-0153), [CIP-0156](https://github.com/cardano-foundation/CIPs/tree/master/CIP-0156), and [CIP-0168](https://github.com/cardano-foundation/CIPs/tree/master/CIP-0168)):

### 1. Protocol Version, Semantics Variant (`C` vs `E` vs `G`), and Cost Model JSON Mapping
Verified directly in `PlutusLedgerApi/Common/ProtocolVersions.hs`, `PlutusLedgerApi/{V1,V2,V3,V4}/EvaluationContext.hs`, and `PlutusCore/Evaluation/Machine/ExBudgetingDefaults.hs`:

| Era / Protocol Version | Plutus V1 & V2 | Plutus V3 | Plutus V4 | Builtin Cost Model File Used |
| :--- | :--- | :--- | :--- | :--- |
| Chang / Plomin (PV 9–10) | `VariantB` | `VariantC` | — | `builtinCostModelC.json` (V3) |
| **van Rossem (PV 11, mainnet)** | `VariantD` | **`VariantE`** | — | **`builtinCostModelE.json`** (V3) |
| **Dijkstra (PV 12, upcoming)** | `VariantF` (`D` JSON) | **`VariantG`** | **`VariantG`** | **`builtinCostModelE.json`** (V3 & V4) |

- **`PlutusV4` only ever uses `DefaultFunSemanticsVariantG`** (`uplc evaluate -S G`, which is also `uplc`'s default), and `cekCostModelForVariant DefaultFunSemanticsVariantG` loads **`builtinCostModelE.json`** (`sha256: 40b68705...`) + `cekMachineCostsE.json` (`sha256: 37b37d3c...`, identical to `C`).
- **Why earlier docs referenced `C`:** `PlutusCore/DataFilePaths.hs:27` retains a stale alias `latestBuiltinCostModelFile = builtinCostModelFileC`. All 12 `Value` and Batch 7 builtins are identical between `C` and `E`, while **5 builtins differ (`C` → `E`)**: `divideInteger` & `modInteger` (`const_above_diagonal` → `above_and_below_diagonal`, `c11: 549 → 960`), `quotientInteger` & `remainderInteger` (`c11: 549 → 960`), and `equalsByteString` (`const: 24548 → 30623`, `intercept: 29498 → 28755`, `slope: 38 → 75`). Semantically, `D`/`E` enable `ensurableInteger` (`CInteger` 262,143-bit bound) whereas `F`/`G` turn it back off.
- **Backport to V1–V3 & live PV11 distinction:** Live PV11 mainnet currently deploys **332/332/350** parameters (before the 19 Batch 7 additions and 15 `Value` repricings). In `PlutusLedgerApi/{V1,V2,V3,V4}/ParamName.hs`, the proposed Dijkstra update appends Batch 7 (`multiIndexArray`, `assetCount`, `policies`, `keepPolicies`, `dropPolicies`) across all four language tables (**V1/V2 = 351 params**, **V3/V4 = 369 params**).

### 2. Empirical Audit Findings from `benching-conway.csv` vs. `builtinCostModelE.json`
Automated residual checks across the upstream CSV and JSON powering `plutus.cardano.intersectmbo.org/cost-models/` highlight exact targets for both challenges:

- **`ListToArray` (`linear_in_x`) — live undercharge in `benching-conway.csv`:** Unlike `MultiIndexArray`, `Benchmarks/Arrays.hs:benchListToArray` allocates contiguous lists via `replicateM`, yet **26/100** rows still exceed predicted ExCPU and **11/100** exceed `1.20×`, peaking at **`1.348×`** (`156.6 µs` actual vs `116.2 µs` predicted at `n = 4,678`). Under scattered heap layouts constructed by an adversarial UPLC script, this gap is a prime red-team target for `plutus-v4-cost-redteam`.
- **`MultiIndexArray` (`quadratic_in_y`, capped at `1,024` indices):** `Benchmarks/Arrays.hs` (`Note [Scattered index lists]`) interleaves index cons cells with variable-stride 256 B spacers inside `GHC.Compact` (up to 100 MB scatter) to capture GHC cache/TLB misses (`median = 0.964×`, `max = 1.101×`). `plutus-v4-value-builtins` mirrors this with `GHC.Compact` scattered lists in `Workload.hs`.
- **`UnValueData` (`quadratic_in_x`, `c0=1000, c1=128595, c2=1`):** `Benchmarks/Values.hs:304` negates every entry so decoding precomputes `negativesByPolicy` (causing the PV11→PV12 cost jump). Nontrivial samples in `benching-conway.csv` run **22.5%–44.3% below prediction** (`actual/pred = 0.557×–0.775×`, i.e., predictions sit 29%–79% above measured time; `25.1 ms` actual vs `45.0 ms` predicted at `157,397` nodes), primarily because the raw quadratic term (`c2 ≈ 0.263 ps`) rounds upward to integer `1 ps` (separately, `models.R`'s `unValueDataModel` also omits `discard.overhead()`, though adding it leaves shipped coefficients unchanged after intercept flooring), while the 1-node sample sits slightly above prediction (`0.252 µs` vs `0.130 µs`).
- **`KeepPolicies` / `DropPolicies` (`multiplied_sizes`, capped at `256` IDs per CIP-0168):** Upper-enveloped tightly via `multipliedSizesViaFan` (`max = 0.999×` / `1.007×`; typical `0.64×–0.69×`). **CIP-0168 ("A Note on Lovelace")** specifically recommends storing lovelace (`""`) in a separate field outside the outer map so `withoutLovelace` / `lovelaceOf` stay $O(1)$—directly exercised in `plutus-v4-value-builtins`.
- **Governance & Linear Leios framing (CAP 12):** CAP 12 introduces an Endorser Block transaction size off-switch for Linear Leios (where EB budgets scale ~100× to 2,000 Gsteps), reinforcing `plutus-v4-cost-redteam`'s `leios_eb_projected_cpu_s` diagnostic and its PV11-vs-PV12 repriced-builtin tallying indicator (addressing whether `BuiltinValue` repricing must precede or can follow the Dijkstra hard fork).

## Deferred Ideas & Background Notes

- [docs/FUTURE_IDEAS.md](docs/FUTURE_IDEAS.md) — **Next up after publishing these two challenges:** **`plutus-cost-model-audit`** (per-builtin `budgeting-bench` / `models.R` / `benching-conway.csv` worst-case input & fit auditing, plugging directly into `plutus.cardano.intersectmbo.org/cost-models/`), followed by **Idea 3** (`plutigo-v4` / `uplc-turbo-v4` / `plutus-core-cek`), **Idea 4** (on-chain Plutus V4 `kits/uplc` DeFi & Array-crypto challenges), **Idea 5** (multi-axis `cb` Research challenges), and the `utxoCostPerByte` vs. Plutus V4 workstream triage.

## Toolchain Setup (Omarchy-Friendly, Zero `sudo`)

Managed per-project via [mise.toml](mise.toml), [pyproject.toml](pyproject.toml) (`uv`), project-local `.toolchain/` (official `cb 0.6.4`, GHC `9.6.7`, Cabal `3.16.0.0`, Cardano `libsecp256k1 0.6.0` + `libblst 0.3.14`), and a rootless Podman `ubuntu:24.04` CI mirror ([Containerfile.ci](Containerfile.ci)):

```bash
# Install mise tools (uv, rust, go, ghcup), uv .venv, cb-v0.6.4, Cardano C libs, and GHC 9.6.7 + Cabal
mise trust && mise install
mise run bootstrap
mise run install-haskell
mise run doctor

# Lint, validate all cb TOMLs, run real `cb rank`, and run all 31 offline unit tests
mise run lint
mise run test

# Run real cb preflight (offline mock mode)
CB_MOCK=1 mise exec -- cb preflight plutus-v4-cost-redteam

# Build rootless Podman ubuntu:24.04 CI mirror (adds Valgrind Callgrind + exact CI parity, zero sudo)
mise run ci-build-image
mise run spike-value
mise run spike-redteam
```

*(Optionally, to run Valgrind natively on the Omarchy host instead of inside rootless Podman, install `sudo pacman -S valgrind`.)*

## Native Verification & Publication Checklist (`ubuntu-24.04` / x86_64 Linux)

Both scaffolds are natively verified on x86_64 Linux with GHC 9.6.7, Cabal 3.16, Valgrind 3.25.1, and `cb 0.6.4`:
1. `mise run lint && mise run test` — schema validation, `cb rank`, and all Python self-tests pass.
2. `mise exec -- cb preflight plutus-v4-cost-redteam` & `mise exec -- cb preflight plutus-v4-value-builtins` — native Callgrind `Ir`, paired BCCB/CBBC wall-time guard, A/A noise check, and broken-fixture rejections pass cleanly.
3. Optional `CB_SECONDARY=1` run in `challenges/plutus-v4-cost-redteam/` verifies live 3-node diagnostics (Haskell `uplc -S G`, Rust Amaru `amaru-uplc`, Go Dingo `plutigo`).
4. Ready for community review and `improve.blue` / `auto-research-challenge-builder` submission.
