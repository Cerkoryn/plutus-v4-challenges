# Future `improve.blue` Challenge Ideas & Cardano Parameter Context

Saved brainstorming notes for additional Plutus V4 / Cardano optimization challenges and background context beyond our first two active scaffolds (`plutus-v4-cost-redteam` and `plutus-v4-value-builtins`).

---

## 0. Next Up (Priority After Publishing Our First Two Challenges): `plutus-cost-model-audit` — Per-Builtin `budgeting-bench` & `models.R` Fit Auditor

> **Queue note:** Hold implementation until `plutus-v4-cost-redteam` and `plutus-v4-value-builtins` are finalized and published on `improve.blue`, then build this next alongside upstream Plutus cost-model tooling.

### Why this complements `plutus-v4-cost-redteam`
While **`plutus-v4-cost-redteam`** audits the **standalone UPLC / CEK evaluator surface** (finding Flat UPLC 1.1.0 `UnrestrictedProgram` inputs within study `10B ExCPU / 16.5M ExMemory` limits whose real Haskell execution maximizes CPU work, with ledger `deserialiseScript` admission verified on triage), the Plutus team's calibration pipeline (`budgeting-bench` → `benching-conway.csv` → `models.R` → `builtinCostModelE.json` → `https://plutus.cardano.intersectmbo.org/cost-models/`) has a second, equally high-leverage audit surface: **per-builtin benchmark coverage and regression-fit auditing**.

An initial audit of `benching-conway.csv` vs. `builtinCostModelE.json` immediately surfaced live findings demonstrating the value of automating this loop:
1. **`ListToArray` (`linear_in_x`) live undercharge + missing scatter:** Even on the *existing* contiguous `replicateM` lists in `Benchmarks/Arrays.hs:benchListToArray`, **26/100** rows exceed predicted ExCPU and **11/100** exceed `1.20×` (peaking at **`1.348×`**: `156.6 µs` actual vs `116.2 µs` predicted at `n = 4,678`). Unlike `benchMultiIndexArray` (`Note [Scattered index lists]`), `benchListToArray` does not scatter cons cells across `GHC.Compact`—leaving a clear worst-case generator blind spot.
2. **`UnValueData` (`quadratic_in_x`) rounding & overhead audit:** Nontrivial samples run **22.5%–44.3% below prediction** (`actual/pred = 0.557×–0.775×`, equivalent to predictions 29%–79% above measured time), driven primarily by rounding the raw quadratic coefficient (`c2 ≈ 0.263 ps`) upward to integer `1 ps`; separately, `models.R`'s `unValueDataModel` omits `discard.overhead()` (unlike `unionValueModel`, `multiIndexArrayModel`, `keepPoliciesModel`, `dropPoliciesModel`, though adding it leaves shipped integer coefficients unchanged after intercept flooring), while the 1-node sample exceeds prediction (`0.252 µs` vs `0.130 µs`).
3. **Worst-case input-shape coverage for `Value` & Batch 7 (`Benchmarks/Values.hs`):** Systematically testing whether `signSweep`, `hitSweep`, `depthSweep`, `shapeSweep`, and `unValueDataBenchmark` truly hit the worst-case tree shapes, key distributions, GHC cache layouts, and negative-count mixtures—or whether synthetic input generators can push `actual_ps / predicted_ExCPU` above `1.0×` on any of the 106 builtins.

### Candidate Challenge / Auto-Research Design
- **Two complementary tracks (choose Simple vs. Research when scoping):**
  - **Track A (Worst-Case Builtin Input Generator Search — `resource` / `maximise`):** Given a target Plutus builtin (or rotating family: `Arrays`, `Values`, `ByteStrings`, `Integers`, `Crypto`), evolve valid Haskell input-generator specifications (respecting on-chain size/value/budget bounds, including `GHC.Compact` heap layouts and adversarial key/tree shapes) to **maximize `measured_net_ps / predicted_ExCPU`** (or Callgrind `Ir / predicted_ExCPU` guarded by Criterion wall time) against `builtinCostModelE.json` (`Variant G`). Any generator exceeding `1.0×` (or beating `benching-conway.csv`'s existing worst point) produces a ready-to-PR `budgeting-bench` test case for `IntersectMBO/plutus` and—for any of the 16 builtins with dedicated pages on `plutus.cardano.intersectmbo.org/cost-models/`—can be plotted directly via its branch/CSV URL controls.
  - **Track B (Automated `benching-conway.csv` + `models.R` Fit & Residual Auditor — CI / GitHub-runner tool):** Lightweight automated audit harness (ergonomically similar to `rssgov.xyz`, running in 10–15 minutes on a standard GitHub runner) that sweeps all 106 builtins across `benching-conway.csv`, `builtinCostModel{C,D,E}.json`, and `models.R`, flagging: (a) missing `discard.overhead()` / intercept anchoring & integer-rounding gaps, (b) `actual / predicted > 1.10×` undercharges and `predicted / actual > 1.50×` systematic overcharges, (c) multi-modality / cache-regime splits, and (d) PV11 vs. PV12 delta sensitivity.
- **Direct handoff to Plutus experts:** Outputs drop straight into `IntersectMBO/plutus/plutus-core/cost-model/budgeting-bench/` and pair cleanly with the 16 interactive builtin pages (and any new pages added) at `https://plutus.cardano.intersectmbo.org/cost-models/`.

---

## 1. Triage: `utxoCostPerByte` vs. Plutus V4 Cost Models

Related Cardano parameter research falls into **two distinct workstreams**:

| Workstream | Files / Links | Governing Mechanism | Fit for `improve.blue` |
| :--- | :--- | :--- | :--- |
| **Plutus V4 Cost Models & VM Performance** | `IntersectMBO/plutus` (`builtinCostModelE.json`, `cost-model-overview`, `budgeting-bench`), `SAIB-Inc/cardano-plutus-vm-benchmark`, Node `11.2.4` report, Sundae Musashi (`praos` vs `max`) | Deterministic `ExCPU` (`1 unit ≈ 1 ps` on Haskell ref box) and `ExMemory` (`1 unit = 8 B`), calibrated from `budgeting-bench` + `models.R`; capped by `maxTxExecutionUnits` (`10B` steps / `16.5M` mem), Praos `maxBlockExecutionUnits` (`20B` / `72M`), and Linear Leios EB limits (`2,000B` / `7B` on Musashi). | **Excellent.** Clean bit-exact correctness oracles, crisp scalar objectives (`Ir` speedup, fee ratio, worst-case DoS ratio), high AI-agent headroom. |
| **`utxoCostPerByte` ("min-ADA") Storage Economics** | Cardano Forum `#157406` (Oct 2026 RFP), `#130547` (PCP-002), `#123123`, `#131319`, `CIPs#1268` (CPS-0037), `CIPs#1328` (UTxO Storage Cost Formula) | Economic deposit (`4,310 lovelace/byte`) defending nodes against persistent UTxO state bloat across InMemory vs. UTxO-HD LSM storage (`node 10.7.0+`) over a 2-year SPO hardware horizon and Linear Leios throughput. | **Poor for a Simple challenge** (fails G1/G2: economic policy judgment, no bit-exact scalar oracle). **Possible narrow offshoot:** a `perf` challenge on UTxO-HD LSM lookup/compaction throughput, or a `CIPs#1328` exact-formula benchmark — kept separate from Plutus V4. |

---

## 2. Consensus & Multi-Node Context Reference

### Praos vs. Ouroboros Linear Leios (CIP-0164 / Sundae Musashi)
- **Praos (current mainnet, PV 11.0):**
  - Block limits: `90,112` B, `20,000,000,000` ExCPU (~20 ms on ref machine), `72,000,000` ExMemory.
  - Bottleneck: 5-second global block diffusion ($\Delta_\text{RB} = 5\text{ s}$) over ~20s block intervals; Plutus CPU is ~0.1% of one core. Node `11.2.4` cut RSS by 8–14% and tail adoption latency by 9%, while Plutus per-tx CPU stayed flat (+0.4%).
- **Linear Leios (Musashi live testnet limits, `chain.musashi.sundae.fi/performance/events`):**
  - Endorser Block (`extension`) limits: **`12,000,000` B (133×)**, **`2,000,000,000,000` ExCPU (100×)**, **`7,000,000,000` ExMemory (97×)**.
  - CIP-0164 empirical mainnet model: `apply ≈ 262.4 µs/tx + 948.7 µs/Gstep`, validated inside a ~4s voting window ($L_\text{vote}$) on a 4-vCPU SPO baseline.
  - **Key implication:** At 2,000 Gsteps/EB, Plutus execution consumes **~2 full CPU-seconds per EB** on Haskell, and CIP-0164 warns that adversarial delayed tx diffusion can dump a sudden burst of heavy Plutus transactions right before EB voting.

### Alternate Nodes & UPLC Evaluators (`SAIB-Inc/cardano-plutus-vm-benchmark`, 2026-05-09, 89 scripts)
| Evaluator | Node / Ecosystem | Language | Geo Mean | vs. Haskell |
| :--- | :--- | :--- | ---: | ---: |
| `llvm-uplc` (JIT) | Experimental | C++ / LLVM | 95.09 µs | 0.54× |
| `Scalus JIT` | Off-chain / JVM | Scala / JVM | 169.09 µs | 0.96× |
| `plutus-core` CEK | `cardano-node` | Haskell | 176.05 µs | **1.00× (cost-model ref)** |
| `uplc-turbo` Bytecode | **Amaru** | Rust | 205.45 µs | 1.17× slower |
| `Plutuz` CEK | Off-chain | Zig | 365.69 µs | 2.08× slower |
| `Chrysalis` CEK | Off-chain | C# / .NET | 386.98 µs | 2.20× slower |
| `Plutigo` CEK | **Dingo** | Go | 551.81 µs | **3.13× slower** |

**Why this matters:** Every node must enforce identical deterministic `ExCPU`/`ExMemory`, but the cost model is calibrated against Haskell. Under Leios, **the slowest production node sets the real DoS ceiling** unless alternate-node VMs close the gap and worst-case `wall-time / ExCPU` ratios are bounded across all three.

---

## 3. Deferred Challenge Ideas (Ideas 3, 4, and 5)

### Idea 3 — Alternate-Node & Reference V4 VM Speed Series *(Simple · Native Perf)*
Three clean sibling challenges directly unlocked by the `plutus-v4-cost-redteam` adversarial corpus:

1. **`plutigo-v4` (Dingo / Go — highest headroom: 3.13× behind Haskell, 5.8× behind LLVM):**
   - **Repo:** `blinklabs-io/plutigo` (pinned baseline `96f8c5a06a8805f73f74e9ae8d54bb2827ea0969`).
   - **Editable surface:** Go CEK machine, Flat decoder, and V4 builtins (`Value`, `Array`, Batch 7).
   - **Metric:** Geometric-mean wall-time / CPU instructions across the 89 `cardano-plutus-vm-benchmark` scripts + salted synthetic Plutus V4 (`Value`/Batch 7) scripts, guarded by a **worst-case `wall-time / ExCPU` tail cap** (using top entries from `plutus-v4-cost-redteam`!).
   - **Oracle:** 100% bit-exact conformance against reference Haskell `uplc` (identical result/error AND identical `ExCPU` & `ExMemory` consumed).
2. **`uplc-turbo-v4` (Amaru / Rust — drops cleanly into `cb`'s `kits/rust`):**
   - **Repo:** `pragma-org/uplc` (pinned baseline `39c82af9b23e2d611f1eac4a905b5e421c755631`).
   - **Goal:** Push Amaru's Rust bytecode VM past Haskell `plutus-core` (`205.5 µs → <150 µs`) with full Plutus V4 builtin support.
   - **Metric:** Callgrind `Ir` speedup + paired BCCB/CBBC wall-time guard, same bit-exact conformance oracle.
3. **`plutus-core-cek` (`cardano-node` / Haskell — using `ledger-cbor`'s `[haskell]` sandbox):**
   - **Repo:** `IntersectMBO/plutus` (`UntypedPlutusCore/Evaluation/Machine/Cek/`).
   - **Goal:** Reduce real CEK step cost below `16,000 ps/step` (environment representation, scope-check overhead, builtin dispatch) so a future recalibration can cut `cek*Cost` across the board.

**Synergy with Idea 2:** Promoted adversarial scripts from `plutus-v4-cost-redteam` become regression/hard-case fixtures in Idea 3's verifier and tail-latency guard!

---

### Idea 4 — On-Chain Plutus V4 `kits/uplc` Fee Challenges *(Simple · UPLC Resource)*
All existing `improve.blue` UPLC challenges (`aiken-lms`, `plutus-slh-dsa`, `plutus-ml-dsa-44`, `plutus-falcon-512`) target **Plutus V3**. Once Haskell `uplc` & Aiken support V4's 369-parameter cost model and Batch 7 builtins:

- **4a. `plutus-v4-amm-batcher` (DeFi `BuiltinValue` + Batch 7 Kernel):**
  - **Task:** Verify a canonical multi-asset AMM batch settlement (validate $N$ salted orders, isolate protocol tokens with `keepPolicies`/`dropPolicies`, verify multi-asset value conservation and fee invariants) under the proposed 369-param Plutus V4 cost model.
  - **Metric:** `fee_ratio = ref_fee / cand_fee` using mainnet `executionUnitPrices` (`0.0000721` lovelace/step, `0.0577` lovelace/mem, `15` lovelace/ref-script byte).
  - **Value:** Quantifies how real DeFi protocols can adapt to the PV11/V4 `Value` re-pricing hike (`insertCoin`, `unionValue`, `unValueData`, `scaleValue`) using Batch 7 (`assetCount`, `policies`, `keepPolicies`, `dropPolicies`).
- **4b. `plutus-v4-array-crypto` (V4 `Array` + `multiIndexArray` Track for Falcon-512 / ML-DSA-44 / P-256):**
  - **Task:** Port `plutus-falcon-512`, `plutus-ml-dsa-44`, or proposed `plutus-p256` (`improve.blue#160`) to Plutus V4 with `Array`, `indexArray`, `multiIndexArray`, and `Case` on builtins.
  - **Value:** Tests whether O(1) array indexing and `multiIndexArray` (despite its quadratic CPU term in index count $y$) materially lower on-chain PQ/WebAuthn verification fees below V3 records.

---

### Idea 5 — Multi-Axis Research Challenges (`cb new --type research`, Rubric `R1–R5`)
When single-scalar ranking hides crucial architectural trade-offs:

- **5a. `plutus-v4-vm-frontier` (Cross-Architecture VM Design):**
  - **Contract (R1/R2):** Execute Plutus V4 Flat programs with 100% exact output + `ExCPU`/`ExMemory` parity against Haskell `uplc` (whole replacement codebases in any language allowed: AST walker, bytecode VM, template/Cranelift/LLVM JIT).
  - **Axes (R3):** (1) Cold-start compile + execute latency (single-use tx), (2) Warm execution latency (reused reference script), (3) Worst-case `ms / 10B ExCPU` on adversarial corpus (DoS safety), (4) Peak RSS memory.
  - **Why Research, not Simple:** JITs like `llvm-uplc` dominate warm loops but can lose on cold single-tx scripts or compilation DoS; plotting the full Pareto frontier informs Amaru/Dingo/node architects directly.
- **5b. `plutus-v4-cost-model-fitter` (Sound Multi-Node Calibration):**
  - **Contract (R1/R2):** Given pinned benchmark timing matrices across `plutus-core`, `uplc-turbo`, and `plutigo`, output candidate builtin costing coefficients (within existing parameter shapes, or proposing new shapes on a separate contract) that pass a **mechanical soundness gate**: `predicted_ExCPU >= max_node_measured_ps` on 100% of training AND held-out adversarial points.
  - **Axes (R3):** (1) Median overcharge ratio on representative workloads and synthetic pairs (PR `#8052` reduced `unionValue`'s worst synthetic predicted/measured ratio from `4.85×` to `3.95×`), (2) Worst-case undercharge margin across nodes, (3) Coefficient complexity / parameter count.

---

## 4. Suggested Rollout Order

1. **Now:** Finalize and publish **Idea 1 (`plutus-v4-value-builtins`)** and **Idea 2 (`plutus-v4-cost-redteam`)** — aligned on `Variant G` / `builtinCostModelE.json` and natively verified with `cb preflight` ahead of the Dijkstra (PV12) hard fork.
2. **Next Up (Priority):** Build **`plutus-cost-model-audit`** (Section 0: per-builtin `budgeting-bench` worst-case input generator & `models.R` fit auditor).
3. **After That:** Launch **Idea 3 (`plutigo-v4` & `uplc-turbo-v4`)** seeded with the worst adversarial scripts discovered by `plutus-v4-cost-redteam`, directly derisking Linear Leios EB budgets across alternate nodes.
4. **Post-PV12 / V4 Tooling Ready:** Launch **Idea 4a (`plutus-v4-amm-batcher`)** and **Idea 5a (`plutus-v4-vm-frontier`)**.
