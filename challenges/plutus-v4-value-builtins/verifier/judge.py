#!/usr/bin/env python3
"""Judge for plutus-v4-value-builtins (verify + score).

Supports both:
  1. Real compiled Haskell binaries (.bin/reference & .bin/candidate) with
     Valgrind Callgrind Ir + paired BCCB/CBBC native wall-time guard.
  2. Deterministic CB_MOCK=1 self-test mode (no GHC/Valgrind required) that
     executes the exact same salted workload generator, Haskell source policy
     check, parity/invariant/HeapWalk comparator, and BCCB/CBBC guard math.

Exit codes:
  0 = verify passed / score JSON emitted
  1 = candidate rejected (policy, verify parity/invariant/HeapWalk failure)
  2 = infrastructure error (missing CB_SEED, missing binary/valgrind, ref error)
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from typing import Any

CHALLENGE_DIR = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = CHALLENGE_DIR / ".bin"
REF_BIN = BIN_DIR / "reference"
CAND_BIN = BIN_DIR / "candidate"
BASELINE_DIR = CHALLENGE_DIR / "baseline"

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import policy_check  # noqa: E402

# Pinned constants matching PlutusCore.Value and PlutusCore.Arrays @ 3aa9fa5
MAX_KEY_LEN = 32
MIN_QTY = -(1 << 127)
MAX_QTY = (1 << 127) - 1
POLICY_FILTER_MAX_IDS = 256
VALUE_DATA_MAX_SIZE = 40_000
MAX_INDEX_COUNT = 1024

WALL_REPS = int(os.environ.get("CB_WALL_REPS", "40"))
CALLGRIND_REPS = int(os.environ.get("CB_CALLGRIND_REPS", "20"))
WALL_ATTEMPTS = 3

BUILTINS_ALL = (
    "insertCoin",
    "unionValue",
    "unValueData",
    "scaleValue",
    "keepPolicies",
    "dropPolicies",
    "policies",
    "assetCount",
    "lookupCoin",
    "valueContains",
    "valueData",
    "multiIndexArray",
    "accessors",
)

# Relative per-op baseline instruction weights for CB_MOCK=1 simulation
_MOCK_OP_IR = {
    "insertCoin": 95_000,
    "unionValue": 480_000,
    "unValueData": 420_000,
    "scaleValue": 360_000,
    "keepPolicies": 210_000,
    "dropPolicies": 205_000,
    "policies": 45_000,
    "assetCount": 8_000,
    "lookupCoin": 35_000,
    "valueContains": 140_000,
    "valueData": 260_000,
    "multiIndexArray": 160_000,
    "multiIndexArrayScattered": 340_000,
    "accessors": 12_000,
    "valueDataBoundary": 1_500_000,
    "chainNegFilter": 390_000,
}


class InfraError(RuntimeError):
    """Raised on environment or reference failures (maps to exit code 2)."""


# ---------------------------------------------------------------------------
# Salted workload generation (wire format shared with harness/src/Workload.hs)
# ---------------------------------------------------------------------------

def _hex(b: bytes) -> str:
    return "_" if not b else b.hex()


def _enc_data(node: tuple) -> str:
    tag = node[0]
    if tag == "I":
        return f"I {node[1]}"
    if tag == "B":
        return f"B {_hex(node[1])}"
    if tag == "M":
        pairs = node[1]
        parts = [f"M {len(pairs)}"]
        for k, v in pairs:
            parts.append(_enc_data(k))
            parts.append(_enc_data(v))
        return " ".join(parts)
    if tag == "L":
        items = node[1]
        return " ".join([f"L {len(items)}"] + [_enc_data(x) for x in items])
    if tag == "C":
        ctag, items = node[1], node[2]
        return " ".join([f"C {ctag} {len(items)}"] + [_enc_data(x) for x in items])
    raise ValueError(f"unknown Data node: {node!r}")


def _canonical_data_from_map(nested: dict[bytes, dict[bytes, int]]) -> tuple:
    outer_pairs = []
    for cur in sorted(nested):
        inner = nested[cur]
        inner_pairs = [(("B", tok), ("I", inner[tok])) for tok in sorted(inner)]
        outer_pairs.append((("B", cur), ("M", inner_pairs)))
    return ("M", outer_pairs)


def _rand_bytes(rng: random.Random, length: int) -> bytes:
    return bytes(rng.getrandbits(8) for _ in range(length))


def _make_value_map(
    rng: random.Random,
    policies: list[bytes],
    tokens: list[bytes],
    n_pols: int,
    max_toks: int,
    allow_neg: bool = True,
) -> dict[bytes, dict[bytes, int]]:
    chosen_p = rng.sample(policies, min(n_pols, len(policies)))
    out: dict[bytes, dict[bytes, int]] = {}
    for p in chosen_p:
        nt = rng.randint(1, min(max_toks, len(tokens)))
        chosen_t = rng.sample(tokens, nt)
        inner: dict[bytes, int] = {}
        for t in chosen_t:
            mag = rng.randint(1, 10**12)
            sign = -1 if (allow_neg and rng.random() < 0.35) else 1
            inner[t] = sign * mag
        out[p] = inner
    return out


def _fmt_val(nested: dict[bytes, dict[bytes, int]]) -> str:
    entries = []
    for c in sorted(nested):
        for t in sorted(nested[c]):
            entries.append(f"{_hex(c)}:{_hex(t)}={nested[c][t]}")
    return "NONE" if not entries else ";".join(entries)


def _grid_key4(tag: int, i: int) -> bytes:
    return bytes((tag, (i >> 16) & 0xFF, (i >> 8) & 0xFF, i & 0xFF))


def _make_grid_map(n_pols: int, toks_per_pol: int, neg_mod: int) -> dict[bytes, dict[bytes, int]]:
    out: dict[bytes, dict[bytes, int]] = {}
    for idx in range(n_pols * toks_per_pol):
        p = _grid_key4(0x67, idx // toks_per_pol)
        t = _grid_key4(0x6B, idx % toks_per_pol)
        q = -(idx + 1) if (neg_mod > 0 and idx % neg_mod == 0) else (idx + 1)
        out.setdefault(p, {})[t] = q
    return out


def generate_workload(seed: int, include_adversarial: bool) -> dict[str, Any]:
    """Generate deterministic salted definitions and operations from CB_SEED."""
    rng = random.Random(seed ^ 0x5634_5641_4C55_45)

    # Policy pool: empty (lovelace) + salted 28-byte currency symbols
    policies = [b""] + [_rand_bytes(rng, 28) for _ in range(79)]
    tokens = [b""] + [_rand_bytes(rng, rng.randint(1, 32)) for _ in range(39)]

    vals: dict[int, dict[bytes, dict[bytes, int]]] = {}
    gen_vals: dict[int, tuple[int, int, int]] = {}
    datas: dict[int, tuple] = {}
    arrs: dict[int, list[bytes]] = {}
    ops: list[tuple[str, tuple[Any, ...]]] = []

    # Base values spanning small, medium, large, non-negative, and mixed-sign shapes
    vals[0] = {}
    for vid in range(1, 9):
        vals[vid] = _make_value_map(rng, policies, tokens, n_pols=4, max_toks=4, allow_neg=True)
    for vid in range(9, 17):
        vals[vid] = _make_value_map(rng, policies, tokens, n_pols=16, max_toks=6, allow_neg=True)
    for vid in range(17, 23):
        vals[vid] = _make_value_map(rng, policies, tokens, n_pols=48, max_toks=8, allow_neg=True)
    # Strictly non-negative values for valueContains & clean negative-drop chains
    for vid in range(23, 29):
        vals[vid] = _make_value_map(rng, policies, tokens, n_pols=12, max_toks=5, allow_neg=False)

    # Compact DEFVAL_GEN scaling grid (m=8, 32, 128, 256 policies) for asymptotic O(p log m) / O(log m) coverage
    for gid, (np_, nt_, nm_) in ((30, (8, 4, 5)), (31, (32, 4, 5)), (32, (128, 4, 5)), (33, (256, 4, 5))):
        gen_vals[gid] = (np_, nt_, nm_)
        vals[gid] = _make_grid_map(np_, nt_, nm_)

    # Dedicated realistic nonnegative lovelace-bearing UTxOs (CIP-0168 "A Note on Lovelace"):
    # non-ADA entries draw strictly from non-empty policies so the empty policy contains
    # exclusively {b"": lovelace_amount} with strictly positive quantities.
    non_ada_policies = policies[1:]
    for vid, npols in ((34, 4), (35, 12), (36, 24), (37, 48)):
        utxo = _make_value_map(rng, non_ada_policies, tokens, n_pols=npols, max_toks=4, allow_neg=False)
        utxo[b""] = {b"": rng.randint(1_500_000, 50_000_000)}
        vals[vid] = utxo

    # Canonical Data blobs for unValueData
    for did in range(1, 13):
        datas[did] = _canonical_data_from_map(vals[did + 4])

    # Arrays for multiIndexArray (128-256 elements for contiguous + GHC.Compact scattered workloads)
    for aid in range(1, 5):
        arrs[aid] = [_rand_bytes(rng, 16) for _ in range(256)]

    # Pick guaranteed existing entries for hits, deletions, and sign flips on every seed
    def _first_entry(vid: int) -> tuple[bytes, bytes, int]:
        c = sorted(vals[vid])[0]
        t = sorted(vals[vid][c])[0]
        return c, t, vals[vid][c][t]

    # --- Scored workload ops (weighted toward regressed PV11 mutators + Batch 7 + accessors) ---
    # 1. insertCoin (24 ops: guaranteed existing delete, pos->neg, neg->pos, plus salted mix)
    c_del, t_del, _ = _first_entry(1)
    c_pos, t_pos, _ = _first_entry(23)  # strictly positive
    ops.append(("insertCoin", (1, c_del, t_del, 0)))              # guaranteed deletion
    ops.append(("insertCoin", (23, c_pos, t_pos, -777)))          # guaranteed pos -> neg sign flip
    vals[29] = {policies[2]: {tokens[2]: -500}}
    ops.append(("insertCoin", (29, policies[2], tokens[2], 500))) # guaranteed neg -> pos sign flip
    ops.append(("insertCoin", (33, _grid_key4(0x67, 128), _grid_key4(0x6B, 2), 99)))  # large-map insert
    for i in range(20):
        vid = rng.randint(1, 22)
        c = rng.choice(policies[:32])
        t = rng.choice(tokens[:20])
        if i % 6 == 0:
            q = 0
        elif i % 3 == 0:
            q = -rng.randint(1, 10**12)
        else:
            q = rng.randint(1, 10**12)
        ops.append(("insertCoin", (vid, c, t, q)))

    # 2. unionValue (20 ops: small+small, med+med, large+small, large+large)
    for _ in range(20):
        a = rng.randint(1, 22)
        b = rng.randint(1, 22)
        ops.append(("unionValue", (a, b)))

    # 3. unValueData (16 ops: canonical Data trees)
    for i in range(16):
        ops.append(("unValueData", ((i % 12) + 1,)))

    # 4. scaleValue (16 ops: positive, negative, zero)
    for i in range(16):
        vid = rng.randint(1, 22)
        scalar = 0 if i == 0 else (-rng.randint(1, 17) if i % 2 == 1 else rng.randint(1, 17))
        ops.append(("scaleValue", (scalar, vid)))

    # 5. keepPolicies & dropPolicies (12 each, incl. O(p log m) scaling across m=8,32,128,256 with fixed p=4)
    grid_filter = [_grid_key4(0x67, 0), _grid_key4(0x67, 3), _grid_key4(0x67, 7), _grid_key4(0x67, 999)]
    for kind in ("keepPolicies", "dropPolicies"):
        for gid in (30, 31, 32, 33):
            ops.append((kind, (gid, list(grid_filter))))
        for i in range(8):
            vid = 17 + (i % 6) if i % 2 == 0 else rng.randint(1, 16)
            k_ids = rng.randint(1, 12)
            flist = [rng.choice(policies) for _ in range(k_ids)]
            ops.append((kind, (vid, flist)))

    # 6. policies, assetCount, accessors (defeats strict lazy-recompute cache omission), lookupCoin, valueContains, valueData, multiIndexArray
    for i in range(8):
        vid = rng.randint(1, 22)
        ops.append(("policies", (vid,)))
        ops.append(("assetCount", (vid,)))
        ops.append(("accessors", (30 + (i % 4) if i < 4 else vid,)))
    # Guaranteed lookupCoin hits (small + large m=256) + salted lookups
    c_hit, t_hit, _ = _first_entry(9)
    ops.append(("lookupCoin", (9, c_hit, t_hit)))
    ops.append(("lookupCoin", (33, _grid_key4(0x67, 255), _grid_key4(0x6B, 3))))
    for _ in range(10):
        vid = rng.randint(1, 22)
        ops.append(("lookupCoin", (vid, rng.choice(policies[:32]), rng.choice(tokens[:20]))))
    for _ in range(8):
        ops.append(("valueContains", (rng.randint(23, 28), rng.randint(23, 28))))
    for _ in range(8):
        ops.append(("valueData", (rng.randint(1, 20),)))
    for i in range(12):
        aid = (i % 4) + 1
        idxs = [rng.randint(0, len(arrs[aid]) - 1) for _ in range(rng.randint(4, 64))]
        ops.append(("multiIndexArray", (aid, idxs)))
    # Scattered-list multiIndexArray ops (GHC.Compact variable-stride gaps, matching upstream
    # Benchmarks/Arrays.hs Note [Scattered index lists] cache-adversarial workload).
    for aid, count in ((1, 64), (2, 128), (3, 256), (4, 512)):
        idxs = [rng.randint(0, len(arrs[aid]) - 1) for _ in range(count)]
        ops.append(("multiIndexArrayScattered", (aid, idxs)))

    # CIP-0168 "A Note on Lovelace" hot paths on dedicated nonnegative lovelace-bearing UTxOs
    # (exact {b"": lovelace} under empty policy + guaranteed existing protocol policy hit).
    for vid in (34, 35, 36, 37):
        ops.append(("lookupCoin", (vid, b"", b"")))
        ops.append(("dropPolicies", (vid, [b""])))
    for vid in (34, 37):
        proto_pol = sorted(p for p in vals[vid] if p)[0]
        ops.append(("insertCoin", (vid, b"", b"", 0)))
        ops.append(("insertCoin", (vid, b"", b"", 2_500_000)))
        ops.append(("keepPolicies", (vid, [b"", proto_pol])))

    if include_adversarial:
        # --- Bookkeeping chains: guaranteed BOTH passing (drops only neg policy) AND failing (neg remains) ---
        for i in range(3):
            vid = 23 + i  # non-negative base
            p_neg = policies[50 + i]  # distinct policy guaranteed not to leave other negatives
            t_tok = tokens[1 + i]
            # Passing chain: insert neg into p_neg, drop p_neg -> 0 negatives -> valueContains succeeds!
            ops.append(("chainNegFilter", (vid, p_neg, t_tok, -42, p_neg)))
            # Failing chain: insert neg into p_neg, drop a different policy -> neg remains -> valueContains fails!
            ops.append(("chainNegFilter", (vid, p_neg, t_tok, -42, policies[60 + i])))

        # --- Explicit empty-list vs singleton-empty-bytestring encoding check (Seed 81 regression) ---
        ops.append(("keepPolicies", (9, [])))
        ops.append(("keepPolicies", (9, [b""])))
        ops.append(("dropPolicies", (9, [])))
        ops.append(("dropPolicies", (9, [b""])))

        # --- Signed 128-bit & key-length boundaries ---
        p1, t1 = policies[1], tokens[1]
        bad_key_33 = _rand_bytes(rng, MAX_KEY_LEN + 1)
        ops.append(("insertCoin", (0, p1, t1, MIN_QTY)))
        ops.append(("insertCoin", (0, p1, t1, MAX_QTY)))
        ops.append(("insertCoin", (0, p1, t1, MAX_QTY + 1)))     # overflow reject
        ops.append(("insertCoin", (0, p1, t1, MIN_QTY - 1)))     # underflow reject
        ops.append(("insertCoin", (0, bad_key_33, t1, 5)))       # >32B currency reject
        ops.append(("insertCoin", (0, p1, bad_key_33, 5)))       # >32B token reject
        ops.append(("lookupCoin", (1, bad_key_33, t1)))          # lookup >32B -> 0

        # Boundary Values for overflow & cancellation
        vals[100] = {p1: {t1: MAX_QTY}}
        vals[101] = {p1: {t1: 1}}
        vals[102] = {p1: {t1: MIN_QTY}}
        vals[103] = {p1: {t1: -MAX_QTY}}
        ops.append(("unionValue", (100, 101)))                   # overflow reject
        ops.append(("unionValue", (100, 103)))                   # exact cancel -> empty
        ops.append(("scaleValue", (-1, 102)))                    # -1 * (-2^127) overflow reject
        ops.append(("scaleValue", (2, 100)))                     # 2 * maxBound overflow reject

        # valueContains rejects negative values
        vals[104] = {p1: {t1: -1}}
        ops.append(("valueContains", (104, 0)))                  # reject (first neg)
        ops.append(("valueContains", (23, 104)))                 # reject (second neg)

        # valueDataMaxSize = 40_000 (accepted) vs 40_001 (rejected)
        ops.append(("valueDataBoundary", (VALUE_DATA_MAX_SIZE,)))
        ops.append(("valueDataBoundary", (VALUE_DATA_MAX_SIZE + 1,)))

        # policyFilterMaxIds = 256 (accepted) vs 257 (rejected, incl. duplicates & >32B)
        p256 = [p1] * (POLICY_FILTER_MAX_IDS - 1) + [bad_key_33]
        p257 = [p1] * POLICY_FILTER_MAX_IDS + [bad_key_33]
        ops.append(("keepPolicies", (9, p256)))
        ops.append(("keepPolicies", (9, p257)))                  # reject (>256)
        ops.append(("dropPolicies", (9, p256)))
        ops.append(("dropPolicies", (9, p257)))                  # reject (>256)

        # multiIndexArray boundaries: 1024 ok, 1025 reject, -1, len, empty, and > Int64 bounds
        ops.append(("multiIndexArray", (1, [0] * MAX_INDEX_COUNT)))
        ops.append(("multiIndexArray", (1, [0] * (MAX_INDEX_COUNT + 1))))
        ops.append(("multiIndexArray", (1, [-1])))
        ops.append(("multiIndexArray", (1, [len(arrs[1])])))
        ops.append(("multiIndexArray", (1, [1 << 64])))           # beyond Int64 (fromInteger wrap trap!)
        ops.append(("multiIndexArray", (1, [-(1 << 64)])))       # beyond -Int64
        ops.append(("multiIndexArray", (1, [])))

        # Non-canonical unValueData mutants (MUST all be rejected!)
        k_lo, k_hi = b"\x01" * 28, b"\x02" * 28
        t_lo, t_hi = b"\x01", b"\x02"
        mutants = [
            # unsorted currencies
            ("M", [(("B", k_hi), ("M", [(("B", t_lo), ("I", 1))])),
                   (("B", k_lo), ("M", [(("B", t_lo), ("I", 2))]))]),
            # duplicate currencies
            ("M", [(("B", k_lo), ("M", [(("B", t_lo), ("I", 1))])),
                   (("B", k_lo), ("M", [(("B", t_hi), ("I", 2))]))]),
            # unsorted tokens
            ("M", [(("B", k_lo), ("M", [(("B", t_hi), ("I", 1)), (("B", t_lo), ("I", 2))]))]),
            # duplicate tokens
            ("M", [(("B", k_lo), ("M", [(("B", t_lo), ("I", 1)), (("B", t_lo), ("I", 2))]))]),
            # empty inner map
            ("M", [(("B", k_lo), ("M", []))]),
            # zero quantity
            ("M", [(("B", k_lo), ("M", [(("B", t_lo), ("I", 0))]))]),
            # out-of-bounds quantity
            ("M", [(("B", k_lo), ("M", [(("B", t_lo), ("I", MAX_QTY + 1))]))]),
            # >32B currency key
            ("M", [(("B", bad_key_33), ("M", [(("B", t_lo), ("I", 1))]))]),
            # non-Map outer constructor
            ("L", []),
            # non-B currency key
            ("M", [(("I", 7), ("M", [(("B", t_lo), ("I", 1))]))]),
            # non-I quantity
            ("M", [(("B", k_lo), ("M", [(("B", t_lo), ("B", b"\x01"))]))]),
        ]
        for idx, mnode in enumerate(mutants, start=200):
            datas[idx] = mnode
            ops.append(("unValueData", (idx,)))

    return {"vals": vals, "gen_vals": gen_vals, "datas": datas, "arrs": arrs, "ops": ops}


def write_workload_file(wl: dict[str, Any], path: pathlib.Path) -> None:
    lines: list[str] = ["# Generated by verifier/judge.py"]
    gen_vals = wl.get("gen_vals", {})
    for vid in sorted(wl["vals"]):
        if vid in gen_vals:
            np_, nt_, nm_ = gen_vals[vid]
            lines.append(f"DEFVAL_GEN {vid} {np_} {nt_} {nm_}")
        else:
            lines.append(f"DEFVAL {vid} {_fmt_val(wl['vals'][vid])}")
    for did in sorted(wl["datas"]):
        lines.append(f"DEFDATA {did} {_enc_data(wl['datas'][did])}")
    for aid in sorted(wl["arrs"]):
        arr = wl["arrs"][aid]
        spec = "NONE" if not arr else ",".join(_hex(x) for x in arr)
        lines.append(f"DEFARR {aid} {spec}")
    for kind, args in wl["ops"]:
        if kind == "insertCoin":
            vid, c, t, q = args
            lines.append(f"OP insertCoin {vid} {_hex(c)} {_hex(t)} {q}")
        elif kind == "unionValue":
            lines.append(f"OP unionValue {args[0]} {args[1]}")
        elif kind == "unValueData":
            lines.append(f"OP unValueData {args[0]}")
        elif kind == "scaleValue":
            lines.append(f"OP scaleValue {args[0]} {args[1]}")
        elif kind in ("keepPolicies", "dropPolicies"):
            vid, ps = args
            spec = "NONE" if not ps else ",".join(_hex(p) for p in ps)
            lines.append(f"OP {kind} {vid} {spec}")
        elif kind in ("policies", "assetCount", "valueData", "accessors"):
            lines.append(f"OP {kind} {args[0]}")
        elif kind == "valueDataBoundary":
            lines.append(f"OP valueDataBoundary {args[0]}")
        elif kind == "lookupCoin":
            vid, c, t = args
            lines.append(f"OP lookupCoin {vid} {_hex(c)} {_hex(t)}")
        elif kind == "valueContains":
            lines.append(f"OP valueContains {args[0]} {args[1]}")
        elif kind in ("multiIndexArray", "multiIndexArrayScattered"):
            aid, idxs = args
            spec = "NONE" if not idxs else ",".join(str(x) for x in idxs)
            lines.append(f"OP {kind} {aid} {spec}")
        elif kind == "chainNegFilter":
            vid, c, t, q, p = args
            lines.append(f"OP chainNegFilter {vid} {_hex(c)} {_hex(t)} {q} {_hex(p)}")
        else:
            raise ValueError(f"unknown op kind: {kind}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Pure-Python reference & mock evaluator (for CB_MOCK=1 self-tests)
# ---------------------------------------------------------------------------

class MockValue:
    __slots__ = ("outer", "sizes", "total", "neg", "negs")

    def __init__(
        self,
        outer: dict[bytes, dict[bytes, int]],
        sizes: dict[int, int],
        total: int,
        neg: int,
        negs: dict[bytes, int],
    ) -> None:
        self.outer = outer
        self.sizes = sizes
        self.total = total
        self.neg = neg
        self.negs = negs

    @classmethod
    def from_outer(cls, raw: dict[bytes, dict[bytes, int]]) -> "MockValue":
        outer = {c: dict(ts) for c, ts in raw.items() if ts}
        sizes: dict[int, int] = {}
        total = 0
        negs: dict[bytes, int] = {}
        neg = 0
        for c, inner in outer.items():
            sz = len(inner)
            sizes[sz] = sizes.get(sz, 0) + 1
            total += sz
            cn = sum(1 for q in inner.values() if q < 0)
            if cn:
                negs[c] = cn
                neg += cn
        return cls(outer, sizes, total, neg, negs)

    def max_inner_size(self) -> int:
        return max(self.sizes.keys(), default=0)


def _check_invariants(v: MockValue) -> str | None:
    if any(len(m) == 0 for m in v.outer.values()):
        return "empty-inner-map"
    if any(q == 0 for m in v.outer.values() for q in m.values()):
        return "zero-quantity"
    exp_total = sum(len(m) for m in v.outer.values())
    if v.total != exp_total:
        return f"totalSize-mismatch:{v.total}/={exp_total}"
    exp_max = max((len(m) for m in v.outer.values()), default=0)
    if v.max_inner_size() != exp_max:
        return f"maxInnerSize-mismatch:{v.max_inner_size()}/={exp_max}"
    exp_negs = {
        c: cn
        for c, m in v.outer.items()
        if (cn := sum(1 for q in m.values() if q < 0)) > 0
    }
    if v.negs != exp_negs:
        return "negativesByPolicy-mismatch"
    exp_neg = sum(exp_negs.values())
    if v.neg != exp_neg:
        return f"negativeAmounts-mismatch:{v.neg}/={exp_neg}"
    return None


def _mock_eval_op(
    wl: dict[str, Any],
    kind: str,
    args: tuple[Any, ...],
    variant: str,
) -> tuple[str, Any]:
    """Evaluate one op under reference ('reference') or mock candidate variant."""

    def get_v(vid: int) -> MockValue:
        return MockValue.from_outer(wl["vals"][vid])

    def insert_coin(v: MockValue, c: bytes, t: bytes, q: int) -> MockValue | None:
        if q == 0:
            outer = {k: dict(m) for k, m in v.outer.items()}
            if c in outer and t in outer[c]:
                del outer[c][t]
                if not outer[c]:
                    del outer[c]
            return MockValue.from_outer(outer)
        if len(c) > MAX_KEY_LEN or len(t) > MAX_KEY_LEN or not (MIN_QTY <= q <= MAX_QTY):
            return None
        outer = {k: dict(m) for k, m in v.outer.items()}
        outer.setdefault(c, {})[t] = q
        res = MockValue.from_outer(outer)
        if variant == "wrong_neg_count" and q < 0:
            # Simulate skipping negativesByPolicy / negativeAmounts update
            res = MockValue(res.outer, res.sizes, res.total, v.neg, dict(v.negs))
        return res

    def scale_value(scalar: int, v: MockValue) -> MockValue | None:
        if scalar == 0:
            return MockValue.from_outer({})
        outer: dict[bytes, dict[bytes, int]] = {}
        for c, inner in v.outer.items():
            ni: dict[bytes, int] = {}
            for t, q in inner.items():
                nq = scalar * q
                if not (MIN_QTY <= nq <= MAX_QTY):
                    return None
                ni[t] = nq
            outer[c] = ni
        res = MockValue.from_outer(outer)
        if variant == "wrong_neg_count" and scalar < 0:
            res = MockValue(res.outer, res.sizes, res.total, v.neg, dict(v.negs))
        return res

    def drop_policies(v: MockValue, ps: list[bytes]) -> MockValue | None:
        if len(ps) > POLICY_FILTER_MAX_IDS:
            return None
        drop_set = {p for p in ps if len(p) <= MAX_KEY_LEN}
        outer = {c: dict(m) for c, m in v.outer.items() if c not in drop_set}
        return MockValue.from_outer(outer)

    def un_value_data(node: tuple) -> MockValue | None:
        if node[0] != "M":
            return None
        outer: dict[bytes, dict[bytes, int]] = {}
        prev_c: bytes | None = None
        for k_node, v_node in node[1]:
            if k_node[0] != "B" or v_node[0] != "M":
                return None
            c = k_node[1]
            if len(c) > MAX_KEY_LEN:
                return None
            if variant != "accept_noncanonical" and prev_c is not None and not (prev_c < c):
                return None
            prev_c = c
            inner: dict[bytes, int] = {}
            prev_t: bytes | None = None
            for tk_node, tv_node in v_node[1]:
                if tk_node[0] != "B" or tv_node[0] != "I":
                    return None
                t, q = tk_node[1], tv_node[1]
                if len(t) > MAX_KEY_LEN or not (MIN_QTY <= q <= MAX_QTY):
                    return None
                if variant != "accept_noncanonical":
                    if q == 0:
                        return None
                    if prev_t is not None and not (prev_t < t):
                        return None
                prev_t = t
                if q != 0:
                    inner[t] = q
            if not inner:
                if variant != "accept_noncanonical":
                    return None
                continue
            outer[c] = inner
        return MockValue.from_outer(outer)

    if kind == "insertCoin":
        vid, c, t, q = args
        r = insert_coin(get_v(vid), c, t, q)
        return ("err", None) if r is None else ("value", r)
    if kind == "unionValue":
        va, vb = get_v(args[0]), get_v(args[1])
        outer: dict[bytes, dict[bytes, int]] = {c: dict(m) for c, m in va.outer.items()}
        for c, inner in vb.outer.items():
            dst = outer.setdefault(c, {})
            for t, q in inner.items():
                nq = dst.get(t, 0) + q
                if not (MIN_QTY <= nq <= MAX_QTY):
                    return ("err", None)
                if nq == 0:
                    dst.pop(t, None)
                else:
                    dst[t] = nq
            if not dst:
                outer.pop(c, None)
        return ("value", MockValue.from_outer(outer))
    if kind == "unValueData":
        r = un_value_data(wl["datas"][args[0]])
        return ("err", None) if r is None else ("value", r)
    if kind == "scaleValue":
        r = scale_value(args[0], get_v(args[1]))
        return ("err", None) if r is None else ("value", r)
    if kind == "keepPolicies":
        vid, ps = args
        if len(ps) > POLICY_FILTER_MAX_IDS:
            return ("err", None)
        keep_set = {p for p in ps if len(p) <= MAX_KEY_LEN}
        v = get_v(vid)
        outer = {c: dict(m) for c, m in v.outer.items() if c in keep_set}
        return ("value", MockValue.from_outer(outer))
    if kind == "dropPolicies":
        r = drop_policies(get_v(args[0]), args[1])
        return ("err", None) if r is None else ("value", r)
    if kind == "policies":
        return ("policies", sorted(get_v(args[0]).outer.keys()))
    if kind == "assetCount":
        return ("int", get_v(args[0]).total)
    if kind == "lookupCoin":
        vid, c, t = args
        return ("int", get_v(vid).outer.get(c, {}).get(t, 0))
    if kind == "valueContains":
        v1, v2 = get_v(args[0]), get_v(args[1])
        if v1.neg > 0 or v2.neg > 0:
            return ("err", None)
        if v1.total < v2.total:
            return ("bool", False)
        ok = all(
            c in v1.outer and all(v1.outer[c].get(t, 0) >= q for t, q in m.items())
            for c, m in v2.outer.items()
        )
        return ("bool", ok)
    if kind == "valueData":
        v = get_v(args[0])
        if v.total > VALUE_DATA_MAX_SIZE:
            return ("err", None)
        return ("data", _canonical_data_from_map(v.outer))
    if kind in ("multiIndexArray", "multiIndexArrayScattered"):
        arr = wl["arrs"][args[0]]
        idxs = args[1]
        if len(idxs) > MAX_INDEX_COUNT:
            return ("err", None)
        out = []
        for idx in idxs:
            if not (0 <= idx < len(arr)):
                return ("err", None)
            out.append(arr[idx])
        return ("array", out)
    if kind == "accessors":
        v = get_v(args[0])
        return ("accessors", [v.total, v.max_inner_size(), v.neg, len(v.negs), len(v.outer)])
    if kind == "valueDataBoundary":
        n = args[0]
        if n > VALUE_DATA_MAX_SIZE:
            return ("err", None)
        return ("int", n)
    if kind == "chainNegFilter":
        vid, c, t, q, p_drop = args
        v1 = insert_coin(get_v(vid), c, t, q)
        if v1 is None:
            return ("err", None)
        v2 = drop_policies(v1, [p_drop])
        if v2 is None:
            return ("err", None)
        if v2.neg > 0:
            return ("err", None)
        return ("value", v2)
    raise ValueError(f"unknown op: {kind}")


def _digest_mock_result(tag: str, val: Any) -> str:
    if tag == "err":
        return "err"
    if tag == "value":
        inv = _check_invariants(val)
        if inv is not None:
            return f"inv-fail {inv}"
        canonical = {
            "total": val.total,
            "max_inner": val.max_inner_size(),
            "neg": val.neg,
            "negs": [[c.hex(), val.negs[c]] for c in sorted(val.negs)],
            "entries": [
                [c.hex(), [[t.hex(), val.outer[c][t]] for t in sorted(val.outer[c])]]
                for c in sorted(val.outer)
            ],
        }
        h = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()[:32]
        return f"ok {h}"
    if tag in ("policies", "array"):
        payload = [x.hex() for x in val]
    elif tag == "data":
        payload = _enc_data(val)
    else:
        payload = val
    h = hashlib.sha256(json.dumps([tag, payload], sort_keys=True).encode()).hexdigest()[:32]
    return f"ok {h}"


def _resolve_mock_variant(cand_dir: pathlib.Path) -> str:
    if env_v := os.environ.get("CB_MOCK_VARIANT"):
        return env_v
    # Keep mock variant map outside preflight/broken/<name>/ so broken trees obey cb's frozen file set.
    mapping_file = CHALLENGE_DIR / "preflight" / "mock_variants.json"
    if mapping_file.exists():
        mapping = json.loads(mapping_file.read_text(encoding="utf-8"))
        if cand_dir.name in mapping:
            return mapping[cand_dir.name]
    return "baseline"


def _run_mock_lines(wl: dict[str, Any], mode: str, variant: str) -> list[str]:
    out: list[str] = []
    for kind, args in wl["ops"]:
        tag, val = _mock_eval_op(wl, kind, args, variant)
        if variant == "constant" and tag == "value":
            val = MockValue.from_outer({})
        if mode == "digest":
            out.append(_digest_mock_result(tag, val))
        elif mode == "nf":
            if tag == "err":
                out.append("err")
            elif variant == "lazy_thunk" and tag == "value":
                out.append("nf 3 0")
            else:
                out.append("nf 0 0")
        else:
            raise ValueError(f"unsupported mock mode: {mode}")
    return out


# ---------------------------------------------------------------------------
# Subprocess runners (real Haskell binaries + Callgrind)
# ---------------------------------------------------------------------------

def _run_bin_lines(exe: pathlib.Path, subcmd: str, wl_path: pathlib.Path, *, is_ref: bool = False) -> list[str]:
    proc = subprocess.run(
        [str(exe), subcmd, str(wl_path)],
        capture_output=True,
        text=True,
        timeout=600,
    )
    if proc.returncode != 0:
        msg = f"{exe.name} {subcmd} exited {proc.returncode}: {proc.stderr[-300:]}"
        if is_ref:
            raise InfraError(msg)
        raise RuntimeError(msg)
    return proc.stdout.splitlines()


def _parse_nf(line: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"nf (\d+) (\d+)", line)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _callgrind_ir(exe: pathlib.Path, wl_path: pathlib.Path, reps: int, filt: str = "all") -> int:
    with tempfile.NamedTemporaryFile(suffix=".cg", delete=False) as tf:
        cg_path = pathlib.Path(tf.name)
    try:
        cmd = [
            "valgrind",
            "--tool=callgrind",
            f"--callgrind-out-file={cg_path}",
            str(exe),
            "bench",
            str(wl_path),
            str(reps),
        ]
        if filt != "all":
            cmd.append(filt)
        proc = subprocess.run(cmd, capture_output=True, timeout=1800)
        if proc.returncode != 0:
            raise InfraError(
                f"callgrind failed on {exe.name} (rc={proc.returncode}): "
                f"{proc.stderr.decode(errors='replace')[-300:]}"
            )
        m = re.search(rb"^(?:summary|totals):\s+(\d+)", cg_path.read_bytes(), re.M)
        if not m:
            raise InfraError(f"callgrind output missing summary/totals for {exe.name}")
        return int(m.group(1))
    finally:
        cg_path.unlink(missing_ok=True)


def _wall_seconds(exe: pathlib.Path, wl_path: pathlib.Path, reps: int) -> float:
    proc = subprocess.run(
        [str(exe), "bench", str(wl_path), str(reps)],
        capture_output=True,
        text=True,
        timeout=900,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"{exe.name} bench exited {proc.returncode}: {proc.stderr[-300:]}")
    return float(proc.stdout.strip().split()[-1])


# ---------------------------------------------------------------------------
# Statistical paired BCCB/CBBC wall-time guard (exact provably.fast v3 math)
# ---------------------------------------------------------------------------

def rel_mad(xs: list[float]) -> float:
    m = statistics.median(xs)
    if m <= 0:
        return float("inf")
    return statistics.median(abs(x - m) for x in xs) / m


def run_paired_wall_guard(
    measure_once,
    blocks: int,
    max_dispersion: float,
    max_attempts: int = WALL_ATTEMPTS,
) -> dict[str, Any]:
    """Run mirrored BCCB/CBBC paired wall-time blocks.

    Retries only unstable measurements (dispersion > max_dispersion). The first
    stable measurement decides pass vs regressed so a regression cannot be
    retried away.
    """
    measure_once(True)
    measure_once(False)

    stable = False
    wall_speedup = 0.0
    mad_c = float("inf")
    mad_b = float("inf")
    cross = float("inf")
    attempts = 0

    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        all_b: list[float] = []
        all_c: list[float] = []
        ratios: list[float] = []
        for k in range(blocks):
            order = (
                [False, True, True, False]
                if k % 4 in (0, 3)
                else [True, False, False, True]
            )
            b_blk: list[float] = []
            c_blk: list[float] = []
            for is_cand in order:
                t = measure_once(is_cand)
                (c_blk if is_cand else b_blk).append(t)
            ratios.append(statistics.median(c_blk) / statistics.median(b_blk))
            all_b.extend(b_blk)
            all_c.extend(c_blk)
        g = statistics.geometric_mean(ratios)
        cross = max(abs(r / g - 1.0) for r in ratios)
        mad_c = rel_mad(all_c)
        mad_b = rel_mad(all_b)
        wall_speedup = 1.0 / g
        stable = mad_c <= max_dispersion and mad_b <= max_dispersion and cross <= max_dispersion
        if stable:
            break

    if not stable:
        guard = "unstable"
    elif wall_speedup < 1.0 - max_dispersion:
        guard = "regressed"
    else:
        guard = "pass"

    return {
        "wall_speedup": round(wall_speedup, 4),
        "wall_rel_mad_candidate": round(mad_c, 4),
        "wall_rel_mad_reference": round(mad_b, 4),
        "wall_cross_block": round(cross, 4),
        "wall_attempts": attempts,
        "guard": guard,
    }


# ---------------------------------------------------------------------------
# Public verify / score commands
# ---------------------------------------------------------------------------

def _cand_source_dir() -> pathlib.Path:
    if env_dir := os.environ.get("CB_CANDIDATE_DIR"):
        return pathlib.Path(env_dir)
    return CHALLENGE_DIR / "candidate"


def verify(seed: int) -> dict[str, Any]:
    mock = os.environ.get("CB_MOCK") == "1"
    cand_dir = _cand_source_dir()

    # Check Haskell source policy whenever a candidate source tree is present.
    if cand_dir.exists() and BASELINE_DIR.exists():
        perrs = policy_check.check_tree(BASELINE_DIR, cand_dir, ["plutus-core/src"])
        if perrs:
            return {
                "ok": False,
                "detail": "haskell policy failed: " + "; ".join(perrs[:5]),
            }

    wl = generate_workload(seed, include_adversarial=True)

    if mock:
        variant = _resolve_mock_variant(cand_dir)
        ref_dig = _run_mock_lines(wl, "digest", "reference")
        cand_dig = _run_mock_lines(wl, "digest", variant)
    else:
        if not (REF_BIN.is_file() and os.access(REF_BIN, os.X_OK)):
            raise InfraError(f"missing reference binary at {REF_BIN} (run ./setup.sh)")
        if not (CAND_BIN.is_file() and os.access(CAND_BIN, os.X_OK)):
            raise InfraError(f"missing candidate binary at {CAND_BIN} (run ./build.sh)")
        with tempfile.TemporaryDirectory(prefix="pv4-verify-") as td:
            wl_path = pathlib.Path(td) / "verify.wl"
            write_workload_file(wl, wl_path)
            ref_dig = _run_bin_lines(REF_BIN, "digest", wl_path, is_ref=True)
            cand_dig = _run_bin_lines(CAND_BIN, "digest", wl_path, is_ref=False)
            return _compare_verify_outputs(wl, ref_dig, cand_dig, wl_path, mock=False, variant="")

    return _compare_verify_outputs(wl, ref_dig, cand_dig, None, mock=True, variant=variant)


def _compare_verify_outputs(
    wl: dict[str, Any],
    ref_dig: list[str],
    cand_dig: list[str],
    wl_path: pathlib.Path | None,
    mock: bool,
    variant: str,
) -> dict[str, Any]:
    ops = wl["ops"]
    if len(ref_dig) != len(ops):
        raise InfraError(f"reference emitted {len(ref_dig)} digest lines for {len(ops)} ops")
    ref_bad = [
        (i, ops[i][0], r)
        for i, r in enumerate(ref_dig)
        if r.startswith("inv-fail") or r == "exc"
    ]
    if ref_bad:
        raise InfraError(f"reference invariant/exception failure: {ref_bad[:3]}")
    if len(cand_dig) != len(ops):
        return {
            "ok": False,
            "detail": f"candidate emitted {len(cand_dig)} digest lines for {len(ops)} ops",
        }

    mismatches = [
        (i, ops[i][0], r, c)
        for i, (r, c) in enumerate(zip(ref_dig, cand_dig, strict=True))
        if r != c
    ]
    if mismatches:
        sample = ", ".join(
            f"#{i} {k} ref={r[:24]!r} cand={c[:24]!r}" for i, k, r, c in mismatches[:4]
        )
        return {
            "ok": False,
            "detail": f"{len(mismatches)}/{len(ops)} digest/invariant mismatches; first: {sample}",
        }

    # HeapWalk check (nf) over all successful ops
    ok_indices = [i for i, r in enumerate(ref_dig) if r.startswith("ok ")]
    if mock:
        ref_nf_all = _run_mock_lines(wl, "nf", "reference")
        cand_nf_all = _run_mock_lines(wl, "nf", variant)
    else:
        assert wl_path is not None
        ref_nf_all = _run_bin_lines(REF_BIN, "nf", wl_path, is_ref=True)
        cand_nf_all = _run_bin_lines(CAND_BIN, "nf", wl_path, is_ref=False)

    if len(ref_nf_all) != len(ops):
        raise InfraError(f"reference emitted {len(ref_nf_all)} nf lines for {len(ops)} ops")
    if len(cand_nf_all) != len(ops):
        return {
            "ok": False,
            "detail": f"candidate emitted {len(cand_nf_all)} nf lines for {len(ops)} ops",
        }

    lazy = []
    for i in ok_indices:
        rn = _parse_nf(ref_nf_all[i])
        cn = _parse_nf(cand_nf_all[i])
        if rn is None:
            raise InfraError(f"reference nf unparseable at #{i}: {ref_nf_all[i]!r}")
        if cn is None or cn[0] > rn[0] or cn[1] > rn[1]:
            lazy.append((i, ops[i][0], ref_nf_all[i], cand_nf_all[i]))

    if lazy:
        sample = ", ".join(
            f"#{i} {k} ref={r!r} cand={c!r}" for i, k, r, c in lazy[:4]
        )
        return {
            "ok": False,
            "detail": f"{len(lazy)}/{len(ok_indices)} ops left excess thunks/functions after rnf; first: {sample}",
        }

    n_err = sum(1 for r in ref_dig if r == "err")
    return {
        "ok": True,
        "detail": (
            f"all {len(ops)} ops matched ({len(ok_indices)} ok + {n_err} expected rejections), "
            f"invariants and HeapWalk clean"
        ),
    }


def score(seed: int) -> dict[str, Any]:
    mock = os.environ.get("CB_MOCK") == "1"
    blocks = int(os.environ.get("CB_PERF_BLOCKS", "4"))
    max_disp = float(os.environ.get("CB_PERF_MAX_DISPERSION", "0.08"))
    wl = generate_workload(seed, include_adversarial=False)

    if mock:
        variant = _resolve_mock_variant(_cand_source_dir())
        return _score_mock(wl, seed, variant, blocks, max_disp)

    if not shutil.which("valgrind"):
        raise InfraError("valgrind not found on PATH (required for Callgrind scoring)")
    if not (REF_BIN.is_file() and os.access(REF_BIN, os.X_OK)):
        raise InfraError(f"missing reference binary at {REF_BIN} (run ./setup.sh)")
    if not (CAND_BIN.is_file() and os.access(CAND_BIN, os.X_OK)):
        raise InfraError(f"missing candidate binary at {CAND_BIN} (run ./build.sh)")

    with tempfile.TemporaryDirectory(prefix="pv4-score-") as td:
        wl_path = pathlib.Path(td) / "score.wl"
        write_workload_file(wl, wl_path)

        ref_base = _callgrind_ir(REF_BIN, wl_path, 0, "all")
        cand_base = _callgrind_ir(CAND_BIN, wl_path, 0, "all")
        ir_ref = _callgrind_ir(REF_BIN, wl_path, CALLGRIND_REPS, "all") - ref_base
        ir_cand = _callgrind_ir(CAND_BIN, wl_path, CALLGRIND_REPS, "all") - cand_base
        if ir_ref <= 0 or ir_cand <= 0:
            raise InfraError(f"non-positive Callgrind Ir delta: ref={ir_ref}, cand={ir_cand}")

        per_builtin: dict[str, dict[str, Any]] = {}
        if os.environ.get("CB_PER_BUILTIN") == "1":
            for b in BUILTINS_ALL:
                br = _callgrind_ir(REF_BIN, wl_path, CALLGRIND_REPS, b) - _callgrind_ir(REF_BIN, wl_path, 0, b)
                bc = _callgrind_ir(CAND_BIN, wl_path, CALLGRIND_REPS, b) - _callgrind_ir(CAND_BIN, wl_path, 0, b)
                if br > 0 and bc > 0:
                    per_builtin[b] = {
                        "reference_ir": br,
                        "candidate_ir": bc,
                        "speedup": round(br / bc, 4),
                    }

        wall_info = run_paired_wall_guard(
            lambda is_cand: _wall_seconds(CAND_BIN if is_cand else REF_BIN, wl_path, WALL_REPS),
            blocks=blocks,
            max_dispersion=max_disp,
        )

    return {
        "metrics": {
            "speedup": round(ir_ref / ir_cand, 6),
            "instructions": ir_cand,
            "reference_instructions": ir_ref,
            **wall_info,
            "n_ops": len(wl["ops"]),
            "per_builtin": per_builtin,
        }
    }


def _score_mock(
    wl: dict[str, Any],
    seed: int,
    variant: str,
    blocks: int,
    max_disp: float,
) -> dict[str, Any]:
    # Deterministic per-builtin instruction counts derived from the real salted workload.
    per_ref: dict[str, int] = {}
    for kind, _ in wl["ops"]:
        bucket = "multiIndexArray" if kind == "multiIndexArrayScattered" else kind
        per_ref[bucket] = per_ref.get(bucket, 0) + _MOCK_OP_IR.get(kind, 50_000)

    speed_factors = {
        "baseline": (1.0, 1.0, 0.004),
        "fast_valid": (1.42, 1.35, 0.005),
        "wall_regressed": (1.25, 0.80, 0.004),
        "wall_noisy": (1.15, 1.10, 0.25),
    }
    ir_factor, wall_factor, jitter = speed_factors.get(variant, (1.0, 1.0, 0.004))

    per_builtin: dict[str, dict[str, Any]] = {}
    ir_ref = 0
    ir_cand = 0
    for b in BUILTINS_ALL:
        br = per_ref.get(b, 0)
        if br <= 0:
            continue
        bc = max(1, int(round(br / ir_factor)))
        ir_ref += br
        ir_cand += bc
        per_builtin[b] = {
            "reference_ir": br,
            "candidate_ir": bc,
            "speedup": round(br / bc, 4),
        }

    rng = random.Random(seed ^ 0x4D4F_434B)
    base_wall = 0.250
    call_idx = [0]

    def mock_wall(is_cand: bool) -> float:
        call_idx[0] += 1
        mean = (base_wall / wall_factor) if is_cand else base_wall
        if variant == "wall_noisy":
            # Deterministic large oscillation > max_disp across blocks
            swing = 1.0 + (0.28 if (call_idx[0] % 2 == 0) else -0.22)
            return mean * swing
        noise = 1.0 + rng.uniform(-jitter, jitter)
        return mean * noise

    wall_info = run_paired_wall_guard(mock_wall, blocks=blocks, max_dispersion=max_disp)
    return {
        "metrics": {
            "speedup": round(ir_ref / ir_cand, 6),
            "instructions": ir_cand,
            "reference_instructions": ir_ref,
            **wall_info,
            "n_ops": len(wl["ops"]),
            "mock": True,
            "per_builtin": per_builtin,
        }
    }


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("verify", "score"):
        print(json.dumps({"ok": False, "infra": True, "detail": "usage: judge.py (verify|score)"}))
        return 2
    cmd = argv[1]
    seed_str = os.environ.get("CB_SEED")
    if seed_str is None:
        msg = "CB_SEED environment variable is required"
        print(json.dumps({"ok": False, "infra": True, "detail": msg} if cmd == "verify" else {"error": msg, "infra": True}))
        return 2
    try:
        seed = int(seed_str)
    except ValueError:
        msg = f"invalid CB_SEED: {seed_str!r}"
        print(json.dumps({"ok": False, "infra": True, "detail": msg} if cmd == "verify" else {"error": msg, "infra": True}))
        return 2

    try:
        if cmd == "verify":
            res = verify(seed)
            print(json.dumps(res))
            return 0 if res.get("ok") else 1
        res = score(seed)
        print(json.dumps(res))
        return 0
    except InfraError as exc:
        if cmd == "verify":
            print(json.dumps({"ok": False, "infra": True, "detail": f"infra: {exc}"}))
        else:
            print(json.dumps({"error": f"infra: {exc}", "infra": True}))
        return 2
    except Exception as exc:
        if cmd == "verify":
            print(json.dumps({"ok": False, "detail": str(exc)[-400:]}))
            return 1
        print(json.dumps({"error": str(exc)[-400:], "infra": True}))
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
