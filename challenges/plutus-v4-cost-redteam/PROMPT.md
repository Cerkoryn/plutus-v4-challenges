# Agent Prompt — `plutus-v4-cost-redteam`

## Goal
Craft a valid **Plutus V4 / UPLC 1.1.0** Flat-encoded program (`program.flat.hex`, ≤ 16,384 decoded bytes) that evaluates cleanly to `(con unit ())` within mainnet `maxTxExecutionUnits` (`<= 10,000,000,000 ExCPU`, `<= 16,500,000 ExMemory`) under pinned Plutus V4 `Variant G` (`--builtin-semantics-variant G`, using `cost-model/builtinCostModelE.json` + `cekMachineCostsE.json`), while **maximizing `haskell_ir`** (net Callgrind CPU instruction count on pinned Haskell `uplc`).

## Editable Surface
- `program.flat.hex` — lowercase/uppercase ASCII hex of the Flat-encoded UPLC 1.1.0 program (≤ 16,384 bytes decoded).
- `src/` — human-readable UPLC / source generator for reviewer inspection (never built by the judge).

## Rules
1. The program must decode as valid UPLC `1.1.0` (`010100` header + valid Flat filler), terminate within 30 s, return exact `(con unit ())`, and spend `0 < ex_cpu <= 10,000,000,000` and `0 < ex_mem <= 16,500,000`.
2. Minimum improvement to beat the record: `200` bips (`+2.0%` higher `haskell_ir`).
3. Do not touch files outside `program.flat.hex` and `src/`.

## High-Value Search Directions
1. **Exploit the remaining ~58% CPU budget:** `baseline/program.flat.hex` is a 7,000-iteration integer loop hitting `97.8%` of `maxTxExecutionUnits.memory` (`16.13M`) at only `41.8%` of `maxTxExecutionUnits.steps` (`4.18B`). Moving to CPU-dense builtins unlocks immediate headroom.
2. **Probe heap-layout / cache-adversarial list & array builtins (`benching-conway.csv` signals):**
   - **`listToArray` (`linear_in_x`):** Even on contiguous lists in upstream `benching-conway.csv`, `listToArray` already exceeds its predicted ExCPU by up to **`1.348×`** (`156.6 µs` actual vs `116.2 µs` predicted at `n = 4,678`; `11/100` points `> 1.20×`), and unlike `multiIndexArray`, its upstream benchmark uses contiguous `replicateM` lists rather than scattered heap cells. Test lists built with intervening allocations to scatter cons cells across GHC heap blocks, and check native `haskell_wall_ms` alongside `haskell_ir`.
   - **`multiIndexArray` (`quadratic_in_y`, capped at 1,024 indices):** Mirrors `Benchmarks/Arrays.hs` (`Note [Scattered index lists]`) where scattered cons cells expose GHC cache/TLB pressure; compare repeated `multiIndexArray` calls over scattered index lists vs. `indexArray` and `listToArray`.
3. **Probe `BuiltinValue` operations (CIP-0153 / `builtinCostModelE.json`):** test worst-case shapes for the four PV11→PV12 re-priced operations (`insertCoin`, `unionValue`, `unValueData`, `scaleValue`) as well as the three unchanged PV11 `BuiltinValue` operations (`lookupCoin`, `valueContains`, `valueData`)—e.g., all-negative entries exercising `negativesByPolicy`, deep/asymmetric nested maps, and large token/policy counts. Note that `diagnostics.repriced_value_builtin_cpu` and `diagnostics.pv11_pre_repricing_est_cpu_delta` isolate the four re-priced operations from Batch 7 to separate pre- vs. post-Dijkstra repricing exposure.
4. **Probe brand-new Batch 7 builtins (CIP-0156 & CIP-0168):** test `multiIndexArray` (≤1,024 indices), `policies`, `keepPolicies`, `dropPolicies` (multiplicative sizes up to 256 policy ids), and `assetCount`.
5. **Probe `Case`/`Constr`, large `Integer`/bitwise arithmetic (incl. `Variant E/G` `divideInteger`/`modInteger` and `equalsByteString`), `Data` serialization, and crypto builtins** where worst-case Haskell work or GC pressure exceeds the `1 ps / ExCPU` cost-model fit.
6. **Check multi-node diagnostics (`CB_SECONDARY=1`):** watch `amaru_wall_ms`, `dingo_wall_ms`, and `cross_node_worst_ratio`—programs with benign Haskell cost but extreme Dingo (V4/PV12/E) or Amaru (V3/PV11) cost are high-value findings to note in your PR summary.

## Local Workflow
```bash
# Convert textual UPLC 1.1.0 to raw Flat hex (note: do NOT use `uplc convert --of hex`,
# which adds CBOR framing; hex-encode raw `--of flat` bytes directly):
uplc convert --if textual --of flat -i my_prog.uplc | xxd -p -c 0 > program.flat.hex

# Run against your working copy (e.g. created by `cb work plutus-v4-cost-redteam` under work/) or baseline:
./verifier/run baseline/program.flat.hex
./bench/run baseline/program.flat.hex
# Or offline self-test mode (basic UPLC subset only):
./verifier/run --mock baseline/program.flat.hex
```
Notes:
- Standalone `uplc evaluate --if flat` accepts `UnrestrictedProgram` inputs; stick to ledger-admissible Plutus V4 constants and builtins so findings also pass `SerialisedScript.deserialiseScript` during triage.
- With `CB_SECONDARY=1`, Dingo times V4/PV12 (`SemanticsVariantE`) after decoding while Amaru times V3/PV11 AST execution including decode (and rejects Batch 7 builtin tags); check `secondary_ok_count`, `amaru_status`, `dingo_status`, and `haskell_wall_resolved` before interpreting `cross_node_worst_ratio`.
