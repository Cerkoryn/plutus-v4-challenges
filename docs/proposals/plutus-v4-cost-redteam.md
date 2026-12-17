# Challenge proposal: Red-team Plutus V4 cost model under Praos, Leios, and multi-node evaluators (`plutus-v4-cost-redteam`)

### The problem

Cardano's proposed Plutus V4 / Dijkstra (PV12) cost-model update (`IntersectMBO/plutus` `builtinCostModelE.json`) sets **369 parameters**—including 19 brand-new parameters for Batch 7 builtins (`multiIndexArray` [CIP-0156], `assetCount`, `policies`, `keepPolicies`, `dropPolicies` [CIP-0168]) and 15 re-priced parameters across four `BuiltinValue` operations (`insertCoin`, `unionValue`, `unValueData`, `scaleValue`).

Three converging shifts make systematic cost-model red-teaming urgent before PV12 enactment:
1. **New builtin & heap-locality surfaces:** Brand-new quadratic (`multiIndexArray`, capped at 1,024 indices because scattered cons cells expose GHC cache effects in `Note [Scattered index lists]`), multiplicative (`keepPolicies`/`dropPolicies`, capped at 256 IDs per CIP-0168), and stateful nested-map (`Value`) builtins are where subtle worst-case cost-model underpricing hides—and even in upstream `benching-conway.csv`, `listToArray` (`linear_in_x`) already undercharges up to **1.348×** on contiguous lists (`11/100` rows `> 1.20×`).
2. **100× Plutus block budgets under Ouroboros Linear Leios (CIP-0164 / Musashi / CAP 12):** Under Praos, `maxBlockExecutionUnits` is `20B ExCPU` (~20 ms per 20 s block). On the live Musashi Linear Leios testnet (`chain.musashi.sundae.fi/performance/events`), Endorser Blocks scale to **`2,000B ExCPU` (100×)**, **`7B ExMemory` (97×)**, and **`12 MB` (133×)**—validated inside a ~4 s voting window ($L_\text{vote}$) on 4-vCPU SPO hardware, motivating CAP 12's Endorser Block transaction-size off-switch. CIP-0164 explicitly warns that an adversary delaying tx diffusion can dump a burst of Plutus-heavy transactions right before voting.
3. **Alternate node diversity (Amaru & Dingo):** Every node enforces the single Haskell-calibrated cost model (`1 ExCPU ≈ 1 ps` on Haskell's reference box), yet `SAIB-Inc/cardano-plutus-vm-benchmark` (2026-05-09, 89 scripts) measures Amaru at **1.17× slower** (`uplc-turbo` bytecode) / **1.52× slower** (AST machine, which our pinned `amaru-uplc@39c82af` adapter invokes) and Dingo's `plutigo` at **3.13× slower** than Haskell `plutus-core`. A script that stays within `maxTxExecutionUnits` on Haskell can still trigger disproportionate CPU work across alternate nodes.

Today, no open automated benchmark systematically searches for worst-case legal Plutus V4 UPLC scripts that maximize real CPU cost per transaction budget before enactment.

### The score

**`haskell_ir`** (higher is better; `direction = "maximise"`, `family = "resource"`, minimum improvement `200` bips = `+2%`): deterministic net Valgrind Callgrind instruction count (`Ir`) of pinned Haskell `uplc evaluate --if flat --builtin-semantics-variant G --restricting 10000000000:16500000 +RTS -V0 -RTS` (Plutus V4's sole ledger semantics variant, backed by `builtinCostModelE.json` + `cekMachineCostsE.json`), minus the fixed startup `Ir` of the trivial 5-byte `(con unit ())` program (`0101004981`).

Why **absolute net `Ir` inside `maxTxExecutionUnits` against a budget-saturating baseline** (rather than `Ir / ExCPU` or a 1-node baseline):
- Eliminates the tiny-denominator startup-overhead exploit (we never divide by a tiny `ex_cpu`).
- Eliminates trivial padding exploits: the starting program (`baseline/program.flat.hex`) is a 35-byte UPLC 1.1.0 7,000-step loop that already saturates **97.8% of `maxTxExecutionUnits.memory`** (`16.13M ExMemory`, `4.18B ExCPU`). To beat it, a candidate must pack genuinely more real CPU work inside the fixed transaction execution limits (`10B ExCPU`, `16.5M ExMemory`, `<= 16,384` B).

Secondary non-ranking diagnostics emitted in `diagnostics`:
- Per-builtin ExCPU breakdown via a separate `uplc evaluate -S G --tallying` pass (`top_builtins`, `repriced_value_builtin_cpu`, `batch7_builtin_cpu`, `pv11_pre_repricing_est_cpu_delta`, `tally_status`) to separate PV11-existing `Value` repricing exposure from Batch 7.
- Paired 4-block BCCB/CBBC native Haskell wall time (`haskell_wall_ms`, `haskell_wall_rel_mad`, `haskell_wall_stable`).
- Exact Linear Leios EB packing projection (`eb_tx_capacity`, `leios_eb_projected_cpu_s`, `effective_ms_per_10gstep`).
- Optional multi-node diagnostics (`CB_SECONDARY=1`): directional native wall times on Amaru (`pragma-org/uplc` AST machine, V3/PV11, fresh arena per run, timing includes Flat decode; lacks Batch 7 decoding such as `assetCount`) and Dingo (`blinklabs-io/plutigo` V4/PV12 with Batch 7 and `SemanticsVariantE`, decode outside timing loop, single-threaded native timing — never Valgrind on Go), plus `cross_node_worst_ratio` over successful runs only.

### How a submission is checked

Submissions use `cb` **patch mode** (`editable = ["program.flat.hex", "src/"]`; no build step—submissions are Flat UPLC data only). Note that `uplc evaluate --if flat` accepts standalone `UnrestrictedProgram` inputs; ledger `SerialisedScript.deserialiseScript` admission (CBOR wrapping, constant-type headers, language/PV builtin gating, constructor-field limits) is checked during triage before claiming on-chain transaction exposure. Every entry must pass:
1. **Cost-model & limit integrity:** SHA-256 verification of pinned `builtinCostModelE.json`, `cekMachineCostsE.json`, and `limits.json` (PV11 tx limits carried forward as study assumptions).
2. **Framing & size bounds:** Regular file (no symlinks), valid even-length ASCII hex, `4 <= decoded_bytes <= 16,384` (`maxTxSize`), UPLC `1.1.0` version header (`010100`), valid Flat trailing filler bit.
3. **Budgeted termination on pinned Haskell `uplc`:** Executes `uplc evaluate --if flat --builtin-semantics-variant G --restricting 10000000000:16500000 +RTS -V0 -RTS` under a 30 s process-group timeout; must exit `0`, return exact `(con unit ())`, and spend `0 < ex_cpu <= 10,000,000,000` and `0 < ex_mem <= 16,500,000`.
4. **Preflight negative patches:** Four committed broken patches (`off-by-one.patch` = 16,385 B, `partial.patch` = invalid hex, `constant.patch` = UPLC 1.0.0, `over-budget.patch` = Ω non-terminating loop exhausting `16.5M ExMemory`) verify rejection paths.
5. **Responsible triage:** Large outliers (>2× baseline or >20 ms/tx native wall time) trigger ledger `deserialiseScript` verification and maintainer & Intersect/Amaru/Dingo review before public highlighting.

### The starting point

- Pinned evaluators & cost models:
  - Reference: [`IntersectMBO/plutus` @ `3aa9fa516d6a741bd9cf4eb286120101e9780160`](https://github.com/IntersectMBO/plutus/tree/3aa9fa516d6a741bd9cf4eb286120101e9780160) (`builtinCostModelE.json`, `cekMachineCostsE.json`, `DefaultFunSemanticsVariantG`, `plutus-executables:exe:uplc` built with `-rtsopts`).
  - Optional secondary nodes: [`pragma-org/uplc` @ `39c82af9`](https://github.com/pragma-org/uplc/tree/39c82af9b23e2d611f1eac4a905b5e421c755631) (Amaru) and [`blinklabs-io/plutigo` @ `96f8c5a0`](https://github.com/blinklabs-io/plutigo/tree/96f8c5a06a8805f73f74e9ae8d54bb2827ea0969) (Dingo).
- Starting program: `baseline/program.flat.hex` (35 bytes, bit-exact UPLC 1.1.0 7,000-iteration countdown loop returning `(con unit ())`, spending `4,183,626,482 ExCPU` and `16,130,402 ExMemory`).

### Links and context

- Upstream Plutus V4 / PV12 cost model: [`IntersectMBO/plutus` `builtinCostModelE.json`](https://github.com/IntersectMBO/plutus/blob/3aa9fa516d6a741bd9cf4eb286120101e9780160/plutus-core/cost-model/data/builtinCostModelE.json) and `PlutusLedgerApi/{V1,V2,V3,V4}/ParamName.hs`.
- Plutus cost-model visualizer & calibration CSV/JSON: [plutus.cardano.intersectmbo.org/cost-models/unvaluedata/index.html](https://plutus.cardano.intersectmbo.org/cost-models/unvaluedata/index.html) (`benching-conway.csv` + `builtinCostModelE.json`).
- [CIP-0164](https://cips.cardano.org/cip/CIP-0164): Ouroboros Linear Leios (Figures 20–21, Plutus-heavy workloads & EB voting constraints).
- Sundae Musashi live Leios testnet limits (`https://chain.musashi.sundae.fi/performance/events`, `https://app.musashi.sundae.fi/performance`).
- [SAIB-Inc/cardano-plutus-vm-benchmark](https://github.com/SAIB-Inc/cardano-plutus-vm-benchmark) (cross-VM UPLC benchmark results, 2026-05-09).
- [CIP-0153](https://cips.cardano.org/cip/CIP-0153) (`BuiltinValue`), [CIP-0156](https://cips.cardano.org/cip/CIP-0156) (`multiIndexArray`), [CIP-0168](https://cips.cardano.org/cip/CIP-0168) (`assetCount`, `policies`, `keepPolicies`, `dropPolicies`).
