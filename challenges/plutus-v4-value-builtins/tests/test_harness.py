#!/usr/bin/env python3
"""Self-tests for plutus-v4-value-builtins (runnable locally with python3, no GHC/Valgrind)."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

CHALLENGE_DIR = pathlib.Path(__file__).resolve().parent.parent
REPO_ROOT = CHALLENGE_DIR.parent.parent
VERIFIER_DIR = CHALLENGE_DIR / "verifier"
BASELINE_DIR = CHALLENGE_DIR / "baseline"
BROKEN_DIR = CHALLENGE_DIR / "preflight" / "broken"

sys.path.insert(0, str(VERIFIER_DIR))
import judge  # noqa: E402
import policy_check  # noqa: E402


def _run_cmd(
    cmd: list[str],
    env_extra: dict[str, str] | None = None,
    cwd: pathlib.Path = CHALLENGE_DIR,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=60)


class TestSchemasAndAssets(unittest.TestCase):
    def test_cb_schema_validator_passes(self) -> None:
        validator = REPO_ROOT / "scripts" / "validate_cb_schemas.py"
        self.assertTrue(validator.is_file(), f"missing {validator}")
        res = _run_cmd([sys.executable, str(validator)], cwd=REPO_ROOT)
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertIn("challenges/plutus-v4-value-builtins/challenge.toml", res.stdout)
        self.assertIn("candidates/plutus-v4-value-builtins.toml", res.stdout)

    def test_challenge_editable_files_exist_in_baseline(self) -> None:
        spec = tomllib.loads((CHALLENGE_DIR / "challenge.toml").read_text(encoding="utf-8"))
        self.assertEqual(spec["paths"]["editable"], ["candidate/"])
        self.assertEqual(spec["haskell"]["src"], ["plutus-core/src"])
        for rel in (
            "plutus-core/src/PlutusCore/Value.hs",
            "plutus-core/src/PlutusCore/Arrays.hs",
        ):
            for root in (BASELINE_DIR, CHALLENGE_DIR / "candidate"):
                p = root / rel
                self.assertTrue(p.is_file(), f"missing file {p}")
                self.assertGreater(p.stat().st_size, 1000)

    def test_pinned_cost_model_matches_summary(self) -> None:
        raw = (CHALLENGE_DIR / "cost-model" / "builtinCostModelE.json").read_bytes()
        import hashlib

        self.assertEqual(
            hashlib.sha256(raw).hexdigest(),
            "40b687050e719d2f291c387623d9c009010c8c5f9abd24a6ce2dc209e1cc7682",
        )
        cm = json.loads(raw.decode("utf-8"))
        # Proposed PV12 / Plutus V4 Value & Batch 7 parameters (identical in C and E)
        self.assertEqual(cm["insertCoin"]["cpu"]["arguments"], {"intercept": 390841, "slope": 30257})
        self.assertEqual(cm["unionValue"]["cpu"]["arguments"]["c10"], 228052)
        self.assertEqual(cm["unionValue"]["cpu"]["arguments"]["c01"], 228052)
        self.assertEqual(cm["unValueData"]["memory"]["arguments"], {"intercept": 14, "slope": 18})
        self.assertEqual(cm["scaleValue"]["cpu"]["arguments"]["slope"], 383231)
        self.assertEqual(cm["multiIndexArray"]["cpu"]["arguments"]["c0"], 326163)
        self.assertEqual(cm["assetCount"]["cpu"]["arguments"], 129043)
        self.assertEqual(cm["policies"]["cpu"]["arguments"]["intercept"], 930912)
        self.assertEqual(cm["keepPolicies"]["cpu"]["arguments"]["slope"], 57077)
        self.assertEqual(cm["dropPolicies"]["cpu"]["arguments"]["slope"], 57932)
        # Variant E / G updates vs older Variant C (PV11 van Rossem + PV12 Dijkstra)
        self.assertEqual(cm["equalsByteString"]["cpu"]["arguments"]["slope"], 75)
        self.assertEqual(cm["divideInteger"]["cpu"]["type"], "above_and_below_diagonal")
        self.assertEqual(cm["divideInteger"]["cpu"]["arguments"]["model"]["arguments"]["c11"], 960)

    def test_shell_scripts_pass_bash_n(self) -> None:
        for script in ("setup.sh", "build.sh", "verifier/run", "bench/run"):
            path = CHALLENGE_DIR / script
            self.assertTrue(path.is_file(), f"missing {script}")
            self.assertTrue(os.access(path, os.X_OK), f"{script} is not executable")
            res = _run_cmd(["bash", "-n", str(path)])
            self.assertEqual(res.returncode, 0, msg=f"bash -n failed for {script}: {res.stderr}")


class TestHaskellPolicyCheck(unittest.TestCase):
    def _copy_baseline(self, tmp: pathlib.Path) -> pathlib.Path:
        dst = tmp / "candidate"
        shutil.copytree(BASELINE_DIR, dst)
        return dst

    def test_baseline_and_pure_edit_pass(self) -> None:
        self.assertEqual(policy_check.check_tree(BASELINE_DIR, BASELINE_DIR, ["plutus-core/src"]), [])
        with tempfile.TemporaryDirectory() as td:
            cand = self._copy_baseline(pathlib.Path(td))
            vp = cand / "plutus-core/src/PlutusCore/Value.hs"
            src = vp.read_text(encoding="utf-8")
            # Adding safe pragma, safe extension, and safe module must pass.
            src = "{-# LANGUAGE Strict #-}\n" + src.replace(
                "import Data.Maybe (fromMaybe, mapMaybe)",
                "import Data.Bits (shiftL)\nimport Data.Maybe (fromMaybe, mapMaybe)",
                1,
            )
            vp.write_text(src, encoding="utf-8")
            errs = policy_check.check_tree(BASELINE_DIR, cand, ["plutus-core/src"])
            self.assertEqual(errs, [])

    def test_rejects_broken_unsafe_import(self) -> None:
        errs = policy_check.check_tree(
            BASELINE_DIR, CHALLENGE_DIR / "tests" / "fixtures" / "unsafe_import", ["plutus-core/src"]
        )
        self.assertTrue(errs, "expected policy_check to reject unsafe_import")
        joined = " ".join(errs)
        self.assertIn("System.IO.Unsafe", joined)

    def test_rejects_sneaky_bypasses(self) -> None:
        cases = [
            ("template_haskell", "{-# LANGUAGE TemplateHaskell #-}\n", "TemplateHaskell"),
            ("magic_hash", "{-# LANGUAGE MagicHash #-}\n", "MagicHash"),
            ("ann_no_space", "{-#ANN module () #-}\n", "ANN"),
            ("options_ghc", "{-# OPTIONS_GHC -O2 #-}\n", "OPTIONS_GHC"),
            ("cpp_in_comment", "{-\n#include \"evil.h\"\n-}\n", "CPP"),
            ("foreign_import", "\nforeign import ccall \"sin\" c_sin :: Double -> Double\n", "foreign"),
            ("extra_unsafe_ident", "\n_hack = unsafeCoerce 1\n", "unsafeCoerce"),
            ("extra_baseline_unsafe", "\n_hack = UnsafeK mempty\n", "UnsafeK"),
            ("run_rw_hash", "\n_hack = runRW# ()\n", "runRW#"),
            ("tab_layout_smuggling", "\n\timport GHC.Exts ()\n", "tab character"),
        ]
        for label, snippet, expected_substr in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as td:
                cand = self._copy_baseline(pathlib.Path(td))
                vp = cand / "plutus-core/src/PlutusCore/Value.hs"
                orig = vp.read_text(encoding="utf-8")
                vp.write_text(snippet + orig if snippet.startswith("{-") else orig + snippet, encoding="utf-8")
                errs = policy_check.check_tree(BASELINE_DIR, cand, ["plutus-core/src"])
                self.assertTrue(errs, f"expected rejection for {label}")
                self.assertIn(expected_substr, " ".join(errs))

        # Widening PlutusPrelude import to pull in re-exported trace must be rejected
        with tempfile.TemporaryDirectory() as td:
            cand = self._copy_baseline(pathlib.Path(td))
            vp = cand / "plutus-core/src/PlutusCore/Value.hs"
            orig = vp.read_text(encoding="utf-8")
            vp.write_text(
                orig.replace("import PlutusPrelude (Pretty (..))", "import PlutusPrelude (Pretty (..), trace)", 1),
                encoding="utf-8",
            )
            errs = policy_check.check_tree(BASELINE_DIR, cand, ["plutus-core/src"])
            self.assertTrue(any("PlutusPrelude" in e for e in errs), errs)

    def test_rejects_added_file_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cand = self._copy_baseline(pathlib.Path(td))
            (cand / "plutus-core/src/PlutusCore/Extra.hs").write_text("module Extra where\n")
            errs = policy_check.check_tree(BASELINE_DIR, cand, ["plutus-core/src"])
            self.assertTrue(any("added file" in e for e in errs), errs)

        with tempfile.TemporaryDirectory() as td:
            cand = self._copy_baseline(pathlib.Path(td))
            vp = cand / "plutus-core/src/PlutusCore/Value.hs"
            vp.unlink()
            vp.symlink_to(BASELINE_DIR / "plutus-core/src/PlutusCore/Value.hs")
            errs = policy_check.check_tree(BASELINE_DIR, cand, ["plutus-core/src"])
            self.assertTrue(any("symlink" in e for e in errs), errs)


class TestVerifierAndBrokenVariants(unittest.TestCase):
    def test_verify_passes_baseline_and_fast_valid_and_salts_by_seed(self) -> None:
        for seed in ("1", "42", "999999"):
            res = _run_cmd(
                ["./verifier/run"],
                env_extra={
                    "CB_MOCK": "1",
                    "CB_SEED": seed,
                    "CB_CANDIDATE_DIR": str(BASELINE_DIR),
                },
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            payload = json.loads(res.stdout)
            self.assertTrue(payload["ok"], payload)
            self.assertIn("HeapWalk clean", payload["detail"])

        # Salted workloads must differ across seeds
        wl1 = judge.generate_workload(1, include_adversarial=True)
        wl2 = judge.generate_workload(2, include_adversarial=True)
        self.assertNotEqual(wl1["vals"][1], wl2["vals"][1])

        # Wire format serialization sanity (including unambiguous NONE vs _ for Seed 81)
        with tempfile.TemporaryDirectory() as td:
            wp = pathlib.Path(td) / "verify.wl"
            judge.write_workload_file(wl1, wp)
            text = wp.read_text(encoding="utf-8")
            for op in judge.BUILTINS_ALL + ("chainNegFilter", "valueDataBoundary"):
                self.assertIn(f"OP {op} ", text)
            self.assertIn("DEFVAL_GEN 33 256 4 5", text)
            self.assertIn("OP keepPolicies 9 NONE", text)
            self.assertIn("OP keepPolicies 9 _", text)
            self.assertIn("OP multiIndexArrayScattered 1 ", text)
            self.assertIn("OP lookupCoin 34 _ _", text)
            self.assertIn("OP dropPolicies 34 _", text)
            self.assertIn(f"OP multiIndexArray 1 {1 << 64}", text)

        # Guaranteed adversarial & lovelace UTxO coverage on every seed
        for s in (0, 1, 7, 42, 81):
            wl = judge.generate_workload(s, include_adversarial=True)
            for vid in (34, 35, 36, 37):
                self.assertEqual(list(wl["vals"][vid][b""].keys()), [b""])
                self.assertGreater(wl["vals"][vid][b""][b""], 0)
                self.assertTrue(all(q > 0 for m in wl["vals"][vid].values() for q in m.values()))
            keep_lovelace_hits = [
                judge._mock_eval_op(wl, k, a, "reference")[1]
                for k, a in wl["ops"]
                if k == "keepPolicies" and a[0] in (34, 37) and len(a[1]) == 2 and a[1][0] == b""
            ]
            self.assertEqual(len(keep_lovelace_hits), 2)
            for mv in keep_lovelace_hits:
                self.assertEqual(len(mv.outer), 2, f"seed {s} missed lovelace+protocol policy hit")
            chain_tags = [
                judge._mock_eval_op(wl, k, a, "reference")[0]
                for k, a in wl["ops"]
                if k == "chainNegFilter"
            ]
            self.assertIn("value", chain_tags, f"seed {s} had no passing chainNegFilter")
            self.assertIn("err", chain_tags, f"seed {s} had no failing chainNegFilter")

    def test_verify_catches_all_four_broken_variants(self) -> None:
        # All preflight/broken/* dirs must pass policy_check (frozen 2-file set) and fail verifier/run
        expected = {
            "off-by-one": "mismatch",
            "partial": "mismatch",
            "constant": "mismatch",
            "lazy-thunk": "excess thunks",
        }
        for variant, needle in expected.items():
            with self.subTest(variant=variant):
                vdir = BROKEN_DIR / variant
                self.assertTrue(vdir.is_dir(), f"missing broken variant dir {vdir}")
                self.assertEqual(
                    policy_check.check_tree(BASELINE_DIR, vdir, ["plutus-core/src"]),
                    [],
                    f"preflight/broken/{variant} must pass haskell policy so cb preflight reaches verifier",
                )
                res = _run_cmd(
                    ["./verifier/run"],
                    env_extra={
                        "CB_MOCK": "1",
                        "CB_SEED": "7",
                        "CB_CANDIDATE_DIR": str(vdir),
                    },
                )
                self.assertEqual(res.returncode, 1, msg=f"{variant}: {res.stdout} {res.stderr}")
                payload = json.loads(res.stdout)
                self.assertFalse(payload["ok"], payload)
                self.assertIn(needle, payload["detail"], payload)

        # Policy-only fixture (outside preflight/broken) must fail verifier on policy
        res_pol = _run_cmd(
            ["./verifier/run"],
            env_extra={
                "CB_MOCK": "1",
                "CB_SEED": "7",
                "CB_CANDIDATE_DIR": str(CHALLENGE_DIR / "tests" / "fixtures" / "unsafe_import"),
            },
        )
        self.assertEqual(res_pol.returncode, 1)
        self.assertIn("haskell policy failed", json.loads(res_pol.stdout)["detail"])

    def test_missing_seed_returns_infra_exit_2(self) -> None:
        env = os.environ.copy()
        env.pop("CB_SEED", None)
        env["CB_MOCK"] = "1"
        res = subprocess.run(
            ["./verifier/run"], cwd=CHALLENGE_DIR, env=env, capture_output=True, text=True
        )
        self.assertEqual(res.returncode, 2)
        payload = json.loads(res.stdout)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload.get("infra"), payload)


class TestScorerAndWallGuard(unittest.TestCase):
    def test_bench_run_baseline_and_fast_valid(self) -> None:
        res_base = _run_cmd(
            ["./bench/run"],
            env_extra={"CB_MOCK": "1", "CB_SEED": "11", "CB_MOCK_VARIANT": "baseline"},
        )
        self.assertEqual(res_base.returncode, 0, msg=res_base.stdout + res_base.stderr)
        mb = json.loads(res_base.stdout)["metrics"]
        self.assertAlmostEqual(mb["speedup"], 1.0, places=4)
        self.assertEqual(mb["guard"], "pass")
        self.assertEqual(set(mb["per_builtin"].keys()), set(judge.BUILTINS_ALL))

        res_fast = _run_cmd(
            ["./bench/run"],
            env_extra={"CB_MOCK": "1", "CB_SEED": "11", "CB_MOCK_VARIANT": "fast_valid"},
        )
        self.assertEqual(res_fast.returncode, 0, msg=res_fast.stdout + res_fast.stderr)
        mf = json.loads(res_fast.stdout)["metrics"]
        self.assertGreater(mf["speedup"], 1.35)
        self.assertGreater(mf["wall_speedup"], 1.25)
        self.assertEqual(mf["guard"], "pass")
        self.assertEqual(mf["wall_attempts"], 1)

    def test_bench_run_catches_wall_regression_without_retrying_away(self) -> None:
        res = _run_cmd(
            ["./bench/run"],
            env_extra={"CB_MOCK": "1", "CB_SEED": "11", "CB_MOCK_VARIANT": "wall_regressed"},
        )
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        m = json.loads(res.stdout)["metrics"]
        self.assertGreater(m["speedup"], 1.2)
        self.assertLess(m["wall_speedup"], 0.92)
        self.assertEqual(m["guard"], "regressed")
        self.assertEqual(m["wall_attempts"], 1)

    def test_bench_run_retries_and_flags_noisy_dispersion(self) -> None:
        res = _run_cmd(
            ["./bench/run"],
            env_extra={"CB_MOCK": "1", "CB_SEED": "11", "CB_MOCK_VARIANT": "wall_noisy"},
        )
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        m = json.loads(res.stdout)["metrics"]
        self.assertEqual(m["guard"], "unstable")
        self.assertEqual(m["wall_attempts"], 3)

    def test_bccb_cbbc_order_and_rel_mad_math(self) -> None:
        self.assertAlmostEqual(judge.rel_mad([10.0, 10.0, 10.0, 10.0]), 0.0)
        self.assertAlmostEqual(judge.rel_mad([9.0, 10.0, 10.0, 11.0]), 0.05)

        seen_orders: list[bool] = []

        def measure(is_cand: bool) -> float:
            seen_orders.append(is_cand)
            return 0.8 if is_cand else 1.0

        info = judge.run_paired_wall_guard(measure, blocks=4, max_dispersion=0.08)
        # First 2 calls are warmup (True, False), then 4 blocks of 4: BCCB, CBBC, CBBC, BCCB
        expected_tail = (
            [False, True, True, False]
            + [True, False, False, True]
            + [True, False, False, True]
            + [False, True, True, False]
        )
        self.assertEqual(seen_orders[:2], [True, False])
        self.assertEqual(seen_orders[2:], expected_tail)
        self.assertEqual(info["guard"], "pass")
        self.assertAlmostEqual(info["wall_speedup"], 1.25, places=4)
        self.assertEqual(info["wall_rel_mad_candidate"], 0.0)
        self.assertEqual(info["wall_rel_mad_reference"], 0.0)
        self.assertEqual(info["wall_cross_block"], 0.0)


if __name__ == "__main__":
    unittest.main()
