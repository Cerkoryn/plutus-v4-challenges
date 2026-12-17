# Preflight broken patches (`plutus-v4-cost-redteam`)

All four patches follow `cb` patch-mode format against `baseline/program.flat.hex` and MUST be rejected by `./verifier/run` (exit 1):

- **`off-by-one.patch`** (`oversized.flat.hex`): `16,385` decoded bytes (`maxTxSize + 1`); rejected on byte limit.
- **`partial.patch`** (`invalid_hex.flat.hex`): malformed non-hex payload; rejected on hex validation.
- **`constant.patch`** (`bad_version.flat.hex`): UPLC version `1.0.0` (`0100004981`); rejected on version `1.1.0` check.
- **`over-budget.patch`** (`over_budget.flat.hex`): bit-exact Flat for Ω = `[(\x -> x x) (\x -> x x)]` (`010100323001001230010011`); genuinely executes until exhausting `maxTxExecutionUnits` (`16.5M ExMemory`).
