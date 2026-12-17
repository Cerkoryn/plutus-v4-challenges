#!/usr/bin/env python3
"""Offline unit tests for plutus-v4-cost-redteam (runnable with python3, no GHC/Valgrind)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
sys.path.insert(0, str(ROOT / "verifier"))
import judge  # noqa: E402


def _run(cmd: list[str], cwd: Path = ROOT, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=60)


class TestRedteamChallenge(unittest.TestCase):
    def test_cb_schemas_and_cost_model_hashes(self) -> None:
        res = _run([sys.executable, str(REPO / "scripts/validate_cb_schemas.py")], cwd=REPO)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        spec = tomllib.loads((ROOT / "challenge.toml").read_text(encoding="utf-8"))
        self.assertEqual(spec["challenge"]["family"], "resource")
        self.assertEqual(spec["challenge"]["direction"], "maximise")
        self.assertNotIn("perf", spec)
        self.assertFalse(spec["inputs"]["salted"])
        self.assertEqual(set(judge.HASHES), {"builtinCostModelE.json", "cekMachineCostsE.json", "limits.json"})
        self.assertEqual(judge.HASHES["builtinCostModelE.json"],
                         "40b687050e719d2f291c387623d9c009010c8c5f9abd24a6ce2dc209e1cc7682")
        for name, expected in judge.HASHES.items():
            actual = hashlib.sha256((ROOT / "cost-model" / name).read_bytes()).hexdigest()
            self.assertEqual(actual, expected, f"checksum mismatch for {name}")

    def test_shell_scripts_syntax_and_executable(self) -> None:
        for rel in ("setup.sh", "verifier/run", "bench/run"):
            p = ROOT / rel
            self.assertTrue(p.is_file(), rel)
            self.assertTrue(os.access(p, os.X_OK), f"{rel} not executable")
            res = _run(["bash", "-n", str(p)])
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_baseline_saturates_budget_and_passes_verify(self) -> None:
        res = _run(["./verifier/run", "--mock", "baseline/program.flat.hex"])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        payload = json.loads(res.stdout)
        self.assertTrue(payload["ok"], payload)
        self.assertIn("4183626482 ExCPU", payload["detail"])
        self.assertIn("16130402 ExMemory", payload["detail"])

    def test_relative_path_argument_works_from_outside_challenge_dir(self) -> None:
        rel = "challenges/plutus-v4-cost-redteam/baseline/program.flat.hex"
        res = _run(["challenges/plutus-v4-cost-redteam/verifier/run", "--mock", rel], cwd=REPO)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(json.loads(res.stdout)["ok"])

    def test_mock_score_matches_native_metrics_and_diagnostics_shape(self) -> None:
        res = _run(["./bench/run", "baseline/program.flat.hex"], env_extra={"CB_MOCK": "1"})
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        out = json.loads(res.stdout)
        self.assertEqual(set(out.keys()), {"metrics", "diagnostics"})
        m, d = out["metrics"], out["diagnostics"]
        self.assertEqual(set(m.keys()), {"haskell_ir", "ex_cpu", "ex_mem", "script_bytes", "mock"})
        self.assertGreater(m["haskell_ir"], 1_000_000)
        self.assertEqual(m["mock"], 1)
        self.assertEqual(d["tally_status"], "mock")
        self.assertEqual(d["top_builtins"], {})
        for key in ("repriced_value_builtin_cpu", "batch7_builtin_cpu", "pv11_pre_repricing_est_cpu_delta"):
            self.assertEqual(d[key], 0)
        self.assertEqual(m["script_bytes"], 35)
        self.assertAlmostEqual(d["haskell_ir_ratio"], 1.0, places=6)
        self.assertGreater(d["eb_tx_capacity"], 0)
        self.assertGreater(d["leios_eb_projected_cpu_s"], 0.0)
        self.assertGreater(d["effective_ms_per_10gstep"], 0.0)

    def test_variant_g_restricting_and_separate_tally(self) -> None:
        with patch.object(judge, "binary", return_value=Path("uplc")):
            budgeted = judge.uplc_eval_cmd(Path("p.flat"), {"steps": 123, "memory": 45})
            tally = judge.uplc_eval_cmd(Path("p.flat"), None)
        for cmd in (budgeted, tally):
            self.assertEqual(cmd[cmd.index("--builtin-semantics-variant") + 1], "G")
        self.assertEqual(budgeted[budgeted.index("--restricting") + 1], "123:45")
        self.assertNotIn("--tallying", budgeted)
        self.assertIn("--tallying", tally)
        self.assertNotIn("--restricting", tally)

    def test_tally_only_includes_builtin_cpu_and_checks_totals(self) -> None:
        report = """(con unit ())
Const                32000              200
Builtin              32000              200
startup                100              100
compute             128000              800
AST nodes                8


AssetCount                  129043               10
UnValueData                 129596               32

Total builtin costs:        258639               42
Time spent executing builtins: 66.88%

Total budget spent:         386739              942
Predicted execution time: 386.739 ns"""
        used = (386739, 942)
        costs = judge.parse_tally(report, used)
        self.assertEqual(costs, {"assetCount": 129043, "unValueData": 129596})
        self.assertEqual(list(judge.builtin_diagnostics(costs)["top_builtins"]), ["unValueData", "assetCount"])
        empty = "AST nodes 1\n\nTotal builtin costs: 0 0\nTotal budget spent: 16100 200"
        self.assertEqual(judge.parse_tally(empty, (16100, 200)), {})
        for bad in ("", report.replace("258639", "258638"), report.replace("386739", "386738"),
                    report.replace("AssetCount", "UnValueData")):
            with self.assertRaises(judge.Infra):
                judge.parse_tally(bad, used)
        with patch.object(judge, "binary", return_value=Path("uplc")), patch.object(judge, "invoke", return_value=b""):
            unavailable = judge.tally_diagnostics(Path("p.flat"), used)
        self.assertIsNone(unavailable["pv11_pre_repricing_est_cpu_delta"])
        self.assertIn("unavailable", unavailable["tally_status"])

    def test_repricing_uses_all_rows_and_excludes_batch7(self) -> None:
        d = judge.builtin_diagnostics({
            "insertCoin": 164, "scaleValue": 138, "unValueData": 134, "unionValue": 129,
            "multiIndexArray": 100, "policies": 200, "assetCount": 300, "keepPolicies": 400, "dropPolicies": 500,
            "valueData": 600, "valueContains": 700, "lookupCoin": 800,
        })
        self.assertEqual(len(d["top_builtins"]), 10)
        self.assertEqual(d["repriced_value_builtin_cpu"], 565)
        self.assertEqual(d["batch7_builtin_cpu"], 1500)
        self.assertEqual(d["pv11_pre_repricing_est_cpu_delta"], 165)

    def test_mock_cost_shapes(self) -> None:
        limits, cek, costs, _ = judge.configuration()
        cap = limits["pv12"]["maxTxExecutionUnits"]
        self.assertEqual(costs["equalsByteString"]["cpu"]["arguments"]["slope"], 75)
        for name in ("divideInteger", "modInteger"):
            self.assertEqual(costs[name]["cpu"]["type"], "above_and_below_diagonal")
        for tag in (3, 4, 5, 6, 15):  # Division family and equalsByteString require native uplc.
            with self.assertRaisesRegex(judge.Reject, "requires native"):
                judge.mock_eval_cek(("Builtin", tag), cek, costs, cap)
        one = ("Const", "int", 1)
        product = ("Apply", ("Apply", ("Builtin", 2), one), one)
        ast = ("Apply", ("Lam", ("Const", "unit", None)), product)
        self.assertEqual(judge.mock_eval_cek(ast, cek, costs, cap), (219053, 902, 8))

    def test_all_four_broken_fixtures_and_committed_patches(self) -> None:
        expected = {
            ("off-by-one", "oversized.flat.hex"): "maxTxSize",
            ("partial", "invalid_hex.flat.hex"): "ASCII hex",
            ("constant", "bad_version.flat.hex"): "1.1.0",
            ("over-budget", "over_budget.flat.hex"): "exceeded maxTxExecutionUnits",
        }
        broken = ROOT / "preflight/broken"
        for (patch_name, hex_name), needle in expected.items():
            with self.subTest(case=patch_name):
                patch_file = broken / f"{patch_name}.patch"
                self.assertTrue(patch_file.is_file(), f"missing committed {patch_file}")
                ptxt = patch_file.read_text(encoding="utf-8")
                self.assertTrue(ptxt.startswith("Challenge: plutus-v4-cost-redteam\n"))
                self.assertIn("diff --git a/program.flat.hex b/program.flat.hex", ptxt)

                res = _run(["./verifier/run", "--mock", str(broken / hex_name)])
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                payload = json.loads(res.stdout)
                self.assertFalse(payload["ok"])
                self.assertNotIn("infra", payload)
                self.assertIn(needle, payload["detail"])

    def test_rejects_error_term_and_non_unit_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # (program 1.1.0 (error)) -> tag 6 = 0110 + filler 0001 -> 0x61
            err_p = Path(td) / "err.flat.hex"
            err_p.write_text("01010061\n", encoding="utf-8")
            res = _run(["./verifier/run", "--mock", str(err_p)])
            self.assertEqual(res.returncode, 1)
            self.assertIn("Error", json.loads(res.stdout)["detail"])

            # (program 1.1.0 (con integer 0)) -> tag 4 (0100) + [0] (100000) + int 0 (00000000) + filler (000001)
            # bits: 0100 1000 | 00 000000 | 00 000001 -> 48 00 01
            int_p = Path(td) / "int.flat.hex"
            int_p.write_text("010100480001\n", encoding="utf-8")
            res2 = _run(["./verifier/run", "--mock", str(int_p)])
            self.assertEqual(res2.returncode, 1)
            self.assertIn("expected (con unit ())", json.loads(res2.stdout)["detail"])

    def test_rejects_symlink_input(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            link = Path(td) / "sym.flat.hex"
            link.symlink_to(ROOT / "baseline/program.flat.hex")
            res = _run(["./verifier/run", "--mock", str(link)])
            self.assertEqual(res.returncode, 1)
            self.assertIn("regular", json.loads(res.stdout)["detail"])

    def test_callgrind_parser_and_bccb_paired_math(self) -> None:
        report = "events: Ir Dr Dw\nfn=main\n1 100 20 10\ntotals: 987654321 100 50\n"
        self.assertEqual(judge.parse_ir(report), 987654321)
        with self.assertRaises(judge.Infra):
            judge.parse_ir("events: Dr\ntotals: 10\n")

        val, ratio, mad = judge.paired([([10.0, 10.0], [15.0, 15.0])] * 4)
        self.assertAlmostEqual(val, 15.0)
        self.assertAlmostEqual(ratio, 1.5)
        self.assertAlmostEqual(mad, 0.0)

    def test_leios_projection_math(self) -> None:
        limits = json.loads((ROOT / "cost-model/limits.json").read_text(encoding="utf-8"))
        # A tx using full 10B ExCPU, 16.5M ExMem, 16,384 B fits min(732, 200, 424) = 200 times in a Musashi EB.
        proj = judge.leios_projection(16384, (10_000_000_000, 16_500_000), 15.0, limits)
        self.assertEqual(proj["eb_tx_capacity"], 200)
        self.assertAlmostEqual(proj["leios_eb_projected_cpu_s"], 3.0, places=4)
        self.assertAlmostEqual(proj["effective_ms_per_10gstep"], 15.0, places=4)

    def test_setup_mock_succeeds(self) -> None:
        res = _run(["./setup.sh", "--mock"])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Mock self-check passed", res.stdout)

    def test_zero_net_unit_and_clamped_wall_stability(self) -> None:
        # Verify common path is used for all three Callgrind calls, zero-net trivial unit scores 0
        # (not Infra exit 2), and clamped wall times mark haskell_wall_resolved/stable False.
        with tempfile.TemporaryDirectory() as td:
            unit_hex = Path(td) / "unit.flat.hex"
            unit_hex.write_text("0101004981\n", encoding="utf-8")
            seen_paths: list[str] = []

            def fake_cg(cmd: list, _report: Path) -> int:
                seen_paths.append(cmd[cmd.index("-i") + 1])
                return 6_000_000 if len(seen_paths) != 2 else 48_000_000

            with (
                patch.object(judge.shutil, "which", return_value="/usr/bin/valgrind"),
                patch.object(judge, "evaluate_native", side_effect=[(4_183_626_482, 16_130_402), (16_100, 200)]),
                patch.object(judge, "callgrind_ir", side_effect=fake_cg),
                patch.object(judge, "time_native_once", return_value=2.0),  # every cand - startup <= 0 -> clamped
                patch.object(judge, "tally_diagnostics", return_value={"tally_status": "ok", **judge.builtin_diagnostics({})}),
                patch.object(judge, "secondary_timings", return_value={"dingo_wall_ms": 0.5, "dingo_status": "ok"}),
            ):
                args = judge.argparse.Namespace(mode="score", path=unit_hex, mock=False, timing_only=False)
                out = judge.run(args)
            self.assertEqual(len(set(seen_paths)), 1, f"expected single common path, got {seen_paths}")
            self.assertEqual(out["metrics"]["haskell_ir"], 0)
            self.assertFalse(out["diagnostics"]["haskell_wall_resolved"])
            self.assertFalse(out["diagnostics"]["haskell_wall_stable"])
            self.assertGreater(out["diagnostics"]["haskell_wall_clamped_samples"], 0)
            self.assertIsNone(out["diagnostics"]["cross_node_worst_ratio"])
            self.assertIsNone(out["diagnostics"]["leios_eb_projected_cpu_s"])
            self.assertIsNone(out["diagnostics"]["effective_ms_per_10gstep"])
            self.assertEqual(out["diagnostics"]["secondary_ok_count"], 1)

            # Resolved-but-unstable candidate timings (e.g. noisy small script) must also suppress derived ratios.
            call_n = [0]

            cand_calls = [0]

            def noisy_wall(path: Path, _cap: dict) -> float:
                call_n[0] += 1
                if call_n[0] <= 4:
                    return 2.0  # warmup + 3 startup samples
                if path.name == "baseline.flat":
                    return 8.0
                cand_calls[0] += 1
                return 2.2 if ((cand_calls[0] - 1) // 2) % 2 == 0 else 4.2  # high block-to-block dispersion, never clamped

            with (
                patch.object(judge.shutil, "which", return_value="/usr/bin/valgrind"),
                patch.object(judge, "evaluate_native", side_effect=[(4_183_626_482, 16_130_402), (500_000, 10_000)]),
                patch.object(judge, "callgrind_ir", side_effect=[6_000_000, 48_000_000, 7_000_000]),
                patch.object(judge, "time_native_once", side_effect=noisy_wall),
                patch.object(judge, "tally_diagnostics", return_value={"tally_status": "ok", **judge.builtin_diagnostics({})}),
                patch.object(judge, "secondary_timings", return_value={"dingo_wall_ms": 0.5, "dingo_status": "ok"}),
            ):
                args2 = judge.argparse.Namespace(mode="score", path=ROOT / "baseline/program.flat.hex", mock=False, timing_only=False)
                out2 = judge.run(args2)
            self.assertTrue(out2["diagnostics"]["haskell_wall_resolved"])
            self.assertFalse(out2["diagnostics"]["haskell_wall_stable"])
            self.assertIsNone(out2["diagnostics"]["cross_node_worst_ratio"])
            self.assertIsNone(out2["diagnostics"]["leios_eb_projected_cpu_s"])
            self.assertIsNone(out2["diagnostics"]["effective_ms_per_10gstep"])


if __name__ == "__main__":
    unittest.main()
