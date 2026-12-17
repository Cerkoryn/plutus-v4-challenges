# `plutus-v4-cost-redteam`

Find UPLC 1.1.0 programs that consume the most Haskell evaluator instructions within the proposed **Plutus V4 / Dijkstra (PV12)** budget. The judge accepts standalone Flat `UnrestrictedProgram` inputs up to 16,384 bytes (`uplc evaluate --if flat -S G`) that return `(con unit ())` within 10 billion ExCPU and 16.5 million ExMemory—PV11 limits carried forward as study assumptions (`cost-model/limits.json`). Confirm ledger admission (`PlutusLedgerApi.Common.SerialisedScript.deserialiseScript`) during triage before asserting on-chain transaction exposure. Only net Callgrind instructions (`haskell_ir`) determine rank.

## Technical brief: Plutus V4 semantics & cost-model alignment

A key open sequencing question for Dijkstra (PV12) is whether repricing four already available `BuiltinValue` operations (`insertCoin`, `scaleValue`, `unValueData`, `unionValue`) must precede the hard fork or can follow it. To separate those concerns cleanly, the judge reports their CPU charges separately from the five new Batch 7 operations. **Start with scripts dominated by the four existing operations and replay them with actual PV11 parameters and language rules.** A script requiring Batch 7 cannot itself demonstrate PV11 exposure.

### Which model is being tested?

Upstream `PlutusLedgerApi/{V1,V2,V3,V4}/ParamName.hs` and `builtinCostModelE.json` propose **351 parameters each for V1 and V2, 369 each for V3 and V4** (compared with live PV11 mainnet's 332/332/350). The update changes 15 parameters across four `BuiltinValue` operations and appends 19 for Batch 7 to each existing language. V4 shares the proposed V3 values and requires PV12. Earlier languages can receive prices in advance of builtin activation.

| Haskell builtin semantics | Default costs | Relevance |
|---|---|---|
| C | C | Legacy default alias in `PlutusCore/DataFilePaths.hs`. All seven Value and five Batch 7 entries agree with E. |
| E | E | Applies the `ensurableInteger` check on affected integer operations, with `CInteger` range −2²⁶²¹⁴³ through 2²⁶²¹⁴³ − 1. |
| **G** | **E** | The sole V4 ledger variant. It disables that integer check. The judge explicitly passes `--builtin-semantics-variant G`. |

See the pinned [V4 evaluation context](https://github.com/IntersectMBO/plutus/blob/3aa9fa516d6a741bd9cf4eb286120101e9780160/plutus-ledger-api/src/PlutusLedgerApi/V4/EvaluationContext.hs), [builtin definitions](https://github.com/IntersectMBO/plutus/blob/3aa9fa516d6a741bd9cf4eb286120101e9780160/plutus-core/plutus-core/src/PlutusCore/Default/Builtins.hs) and [cost selection](https://github.com/IntersectMBO/plutus/blob/3aa9fa516d6a741bd9cf4eb286120101e9780160/plutus-core/plutus-core/src/PlutusCore/Evaluation/Machine/ExBudgetingDefaults.hs). The Haskell executable embeds the defaults. The judge verifies local copies of both E files and `limits.json` by SHA-256.

Only five builtin entries differ between C and E. The CPU interaction coefficient `c11` rises from 549 to 960 for `divideInteger`, `modInteger`, `quotientInteger` and `remainderInteger`. The first two also switch from `const_above_diagonal` to `above_and_below_diagonal`. For `equalsByteString`, the constant changes from 24,548 to 30,623, the intercept from 29,498 to 28,755 and the slope from 38 to 75. The CEK files are identical. The E files at pin `3aa9fa51` match the 17 December upstream snapshot `995d3209` byte for byte.

### What the benchmark data show

The [Plutus experts’ cost-model plots](https://plutus.cardano.intersectmbo.org/cost-models/) pair [benching-conway.csv](https://github.com/IntersectMBO/plutus/blob/3aa9fa516d6a741bd9cf4eb286120101e9780160/plutus-core/cost-model/data/benching-conway.csv) with [builtinCostModelE.json](cost-model/builtinCostModelE.json). To reproduce the unary comparisons below, subtract the CSV `Nop1o/1` time (0.66975 µs) from column `t`, then divide by the model prediction at 1 ps per ExCPU. These are calibration samples. Their ratios need confirmation on complete scripts.

- **`listToArray`** uses `linear_in_x` (1,000 + 24,838 × list length). Even on ordinary contiguous `replicateM` lists, 11 of 100 measurements exceed 1.20× predicted time. The largest ratio is **1.348×** at 4,678 elements, with 156.6 µs measured against 116.2 µs predicted. Compare equally sized lists constructed with and without intervening allocations. Extend the comparison to other list and map traversals.
- **`multiIndexArray`** uses `quadratic_in_y` for at most 1,024 indices. [Note [Scattered index lists]](https://github.com/IntersectMBO/plutus/blob/3aa9fa516d6a741bd9cf4eb286120101e9780160/plutus-core/cost-model/budgeting-bench/Benchmarks/Arrays.hs#L175) describes how the benchmark spaces cons cells apart to capture GHC heap locality and cache costs. Check native wall time as cache misses can add latency without increasing instruction count.
- **`unValueData`** uses `quadratic_in_x` in Data nodes. The [benchmark](https://github.com/IntersectMBO/plutus/blob/3aa9fa516d6a741bd9cf4eb286120101e9780160/plutus-core/cost-model/budgeting-bench/Benchmarks/Values.hs#L298) negates every quantity to exercise `negativesByPolicy` construction. Its [models.R fit](https://github.com/IntersectMBO/plutus/blob/3aa9fa516d6a741bd9cf4eb286120101e9780160/plutus-core/cost-model/data/models.R#L963) omits `discard.overhead()`. Using the same adjusted measurement as above, nontrivial samples run about 23–44% below the charged time (percentage of prediction). The one-node sample exceeds prediction by about 0.12 µs (0.252 vs 0.130 µs).
- **`keepPolicies` and `dropPolicies`** use `multiplied_sizes` with a [CIP-0168](https://cips.cardano.org/cip/CIP-0168) cap of 256 policy IDs. Vary the list length and Value shape independently.

### Reading a score for the sequencing review

After budget verification, Callgrind and paired timing, a separate `uplc evaluate -S G --tallying` pass reports charged CPU and memory per builtin. The judge checks both totals against the restricting run. None of these diagnostics affect the ranking.

| Diagnostic | Interpretation |
|---|---|
| `top_builtins` | Up to ten names mapped to charged ExCPU in descending order. CEK steps are excluded. |
| `repriced_value_builtin_cpu` | ExCPU for `insertCoin`, `scaleValue`, `unValueData` and `unionValue`. Divide by `metrics.ex_cpu` to assess concentration. |
| `batch7_builtin_cpu` | Separate ExCPU for `multiIndexArray`, `policies`, `assetCount`, `keepPolicies` and `dropPolicies`. Zero alone cannot establish PV11 compatibility. |
| `pv11_pre_repricing_est_cpu_delta` | Estimated **additional** ExCPU under the proposal. Sum `charged_cpu × (1 − 1/ratio)` across the four existing operations and round once. |
| `tally_status` | `ok` for a reconciled tally. Mock runs return `mock`, an empty map and zeros. Unavailable tallies give a reason, an empty map and null numeric fields. |

The estimate applies approximate proposed/PV11 slope ratios of 1.64, 1.38, 1.34 and 1.29 respectively. The last is the midpoint of 1.25–1.33. The tally lacks call counts and argument sizes, so this scales whole charges, including intercepts and nonlinear terms. The `unionValue` interaction coefficient actually falls from 6 to 3. **This indicator cannot simulate PV11, establish the sign of the true difference, estimate memory changes or determine an enactment date.**

### Linear Leios and alternate evaluators

The proposed CAP 12 constitutional guardrails include an Endorser Block (EB) transaction-size off-switch. To inform that review, `leios_eb_projected_cpu_s` multiplies startup-adjusted Haskell milliseconds by the number of copies fitting the [Musashi scenario](cost-model/limits.json) and divides by 1,000. Byte, CPU and memory limits all apply. At 2,000 billion ExCPU per EB, 200 full-budget transactions taking 20 ms each require four CPU-seconds. Compare with the four-second voting window while accounting for parallelism, propagation and other validation work. The projection models serial evaluator work only.

With `CB_SECONDARY=1`, [Dingo’s plutigo](https://github.com/blinklabs-io/plutigo/blob/96f8c5a06a8805f73f74e9ae8d54bb2827ea0969/cek/semantics.go) uses V4/PV12 with Batch 7 and its latest semantics E, decoding once outside its timing loop. The pinned [Amaru adapter](https://github.com/pragma-org/uplc/blob/39c82af9b23e2d611f1eac4a905b5e421c755631/crates/uplc/src/program.rs#L51-L94) runs the **AST machine** under V3 with PV11 decoding (lacking Batch 7; SAIB 2026-05-09 measured Amaru AST at `267.72 µs` / `1.52×` vs. `205.45 µs` / `1.17×` for `uplc-turbo` bytecode) and includes Flat decoding inside its timing loop. Both use their own defaults. An `assetCount` probe succeeds on Haskell and Dingo but Amaru rejects tag 103. Review each status and decode-boundary difference before interpreting `cross_node_worst_ratio` (computed over successful runs only). Neither adapter establishes V4 semantics G equivalence.

## Layout

| Path | Role |
|---|---|
| `challenge.toml` | `cb` challenge spec (`family = "resource"`, `direction = "maximise"`, patch mode, `salted = false`) |
| `context.toml` | Public site context, Praos/Leios stakes, and value levers |
| `THREAT_MODEL.md` | Anti-gaming analysis and responsible-triage process |
| `cost-model/` | Pinned `builtinCostModelE.json`, `cekMachineCostsE.json`, and `limits.json` (SHA-256 verified) |
| `baseline/program.flat.hex` | 35-byte bit-exact UPLC 1.1.0 7,000-step loop saturating 97.8% of `maxTxExecutionUnits.memory` |
| `setup.sh` | Builds pinned Haskell `uplc` (with `-rtsopts` for `+RTS -V0 -RTS`) and optional Amaru/Dingo binaries |
| `verifier/run`, `bench/run` | `cb` JSON wrappers (`0`/`1`/`2` exit codes, signal traps, relative-path safe) |
| `verifier/judge.py` | Full UPLC validator, single-pass net Callgrind scorer, paired native wall-time & Leios/multi-node diagnostics, plus `CB_MOCK=1` mini-CEK |
| `preflight/broken/*.patch` | Four `cb preflight` negative patches (`off-by-one`, `partial`, `constant`, `over-budget`) |
| `tests/test_harness.py` | Offline unit test suite runnable immediately with `python3` |

## Quick Start

```bash
# Offline self-tests (no GHC/Valgrind required)
./setup.sh --mock
./verifier/run --mock baseline/program.flat.hex
./bench/run --mock baseline/program.flat.hex
python3 -m unittest discover -s tests -v

# Native Linux x86_64 spike (requires GHC 9.6.7, cabal, libsodium/secp256k1/blst, valgrind)
./setup.sh
./verifier/run baseline/program.flat.hex
./bench/run baseline/program.flat.hex

# Include Amaru (Rust) and Dingo (Go) secondary diagnostics
CB_SECONDARY=1 ./setup.sh
CB_SECONDARY=1 ./bench/run baseline/program.flat.hex
```
