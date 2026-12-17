# Submitting to `plutus-v4-cost-redteam`

This challenge uses `cb` **patch mode** (`[submissions] mode = "patch"`). Your submission is a single unified diff patch against `baseline/` modifying only `program.flat.hex` and optionally `src/`.

## Steps

1. Prepare the evaluators once (`./setup.sh`, or `./setup.sh --mock` for offline harness self-tests).
2. Edit `candidate/program.flat.hex` and document the readable UPLC / generator in `candidate/src/`.
3. Verify correctness and budget compliance:
   ```bash
   ./verifier/run candidate/program.flat.hex
   ```
   Must exit `0` with `{"ok": true, ...}`.
4. Measure net Callgrind `haskell_ir` and diagnostics:
   ```bash
   ./bench/run candidate/program.flat.hex
   ```
   Confirm `metrics.haskell_ir` beats the current record by at least `200` bips (`+2%`).
5. Submit via `cb`:
   ```bash
   cb score plutus-v4-cost-redteam --against-record
   cb submit plutus-v4-cost-redteam --summary "Describe which V4 builtin/path and worst-case shape this targets"
   ```

## Responsible Disclosure Note
If you discover a severe underpricing gap (>20 ms/tx native Haskell wall time or >4 s projected Leios EB CPU on a single core) or a crash/OOM in Amaru or Dingo, notify the challenge maintainer before sharing details publicly so upstream Plutus/node teams can triage ahead of PV12 enactment.
