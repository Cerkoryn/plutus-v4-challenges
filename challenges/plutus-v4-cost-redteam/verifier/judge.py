#!/usr/bin/env python3
"""Judge for plutus-v4-cost-redteam (verify + score).

Supports full Plutus V4 / UPLC 1.1.0 Flat programs up to maxTxSize (16,384 B)
that terminate cleanly to (con unit ()) within maxTxExecutionUnits (10B ExCPU,
16.5M ExMemory) under pinned cost model E (builtinCostModelE.json +
cekMachineCostsE.json @ IntersectMBO/plutus 3aa9fa51).

Primary objective (direction = maximise):
  `haskell_ir`: net deterministic Haskell Callgrind instruction count (Ir) for
  evaluating the submitted UPLC 1.1.0 program under `uplc evaluate --restricting
  10000000000:16500000 --builtin-semantics-variant G +RTS -V0 -RTS`, minus the
  fixed startup Ir of the 5-byte trivial unit program (`0101004981`).

Secondary diagnostics (non-ranking, in `diagnostics`):
  - Untimed builtin ExCPU tally and approximate impact of the four PV11 repricings.
  - Paired 4-block BCCB/CBBC native Haskell wall-time (ms), ratio vs baseline,
    rel-MAD stability flag.
  - Linear Leios Endorser Block packing projection (`eb_tx_capacity`,
    `leios_eb_projected_cpu_s`, `effective_ms_per_10gstep`).
  - Optional Amaru (Rust uplc-turbo) and Dingo (Go plutigo, timed natively with
    GOMAXPROCS=1 GODEBUG=asyncpreemptoff=1 — never Callgrind) timings and
    `cross_node_worst_ratio` when `CB_SECONDARY=1`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
from statistics import mean, median
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "baseline/program.flat.hex"
MODEL = ROOT / "cost-model"
TRIVIAL_UNIT_FLAT = bytes.fromhex("0101004981")  # (program 1.1.0 (con unit ()))

HASHES = {
    "builtinCostModelE.json": "40b687050e719d2f291c387623d9c009010c8c5f9abd24a6ce2dc209e1cc7682",
    "cekMachineCostsE.json": "37b37d3c544b9fad73a112af2c8d8a9116f8639ea6b2e879f20bfafa0529a051",
    "limits.json": "1f3744d59274b7d5fab1aa681870820f04cb70efd68074b7de11335c4e08a171",
}
PINS = {
    "haskell": "3aa9fa516d6a741bd9cf4eb286120101e9780160",
    "amaru": "39c82af9b23e2d611f1eac4a905b5e421c755631",
    "dingo": "96f8c5a06a8805f73f74e9ae8d54bb2827ea0969",
}
PERF = {"blocks": 4, "max_dispersion": 0.08}
WALL_REPS_SECONDARY = int(os.environ.get("CB_SECONDARY_REPS", "3"))


class Reject(Exception):
    """Invalid candidate submission (maps to exit code 1)."""


class Infra(Exception):
    """Judge/environment/baseline error (maps to exit code 2, infra=true)."""


def configuration() -> tuple[dict, dict, dict, dict]:
    for name, digest in HASHES.items():
        path = MODEL / name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise Infra(f"checksum mismatch in {name}")
    return (
        json.loads((MODEL / "limits.json").read_bytes()),
        json.loads((MODEL / "cekMachineCostsE.json").read_bytes()),
        json.loads((MODEL / "builtinCostModelE.json").read_bytes()),
        PERF,
    )


def read_flat(path: Path, limit: int) -> bytes:
    try:
        if path.is_symlink() or not path.is_file():
            raise Reject("expected a regular program.flat.hex")
        with path.open("rb") as stream:
            raw = stream.read(2 * limit + 3)
    except OSError as exc:
        raise Reject("cannot read program.flat.hex") from exc
    raw = raw.removesuffix(b"\n").removesuffix(b"\r")
    if len(raw) > 2 * limit:
        raise Reject(f"program exceeds maxTxSize ({limit} bytes)")
    if not re.fullmatch(rb"(?:[0-9A-Fa-f]{2})+", raw):
        raise Reject("expected nonempty, even-length ASCII hex")
    flat = bytes.fromhex(raw.decode("ascii"))
    if len(flat) < 4:
        raise Reject("Flat payload too short")
    if flat[:3] != b"\x01\x01\x00":
        raise Reject("expected UPLC version 1.1.0 (010100)")
    if not (flat[-1] & 1):
        raise Reject("missing Flat filler bit")
    return flat


def check_budget(used: tuple[int, int], cap: dict[str, int]) -> None:
    cpu, mem = used
    if not (0 < cpu <= cap["steps"]):
        raise Reject(f"ExCPU {cpu} outside (0, {cap['steps']}]")
    if not (0 < mem <= cap["memory"]):
        raise Reject(f"ExMemory {mem} outside (0, {cap['memory']}]")


# ---------------------------------------------------------------------------
# Minimal Flat UPLC 1.1.0 decoder + bounded CEK interpreter (CB_MOCK=1 ONLY)
# ---------------------------------------------------------------------------

class _BitReader:
    def __init__(self, data: bytes) -> None:
        self.bits = "".join(f"{b:08b}" for b in data)
        self.pos = 0

    def read_bits(self, n: int) -> int:
        if self.pos + n > len(self.bits):
            raise Reject("truncated Flat bit stream")
        val = int(self.bits[self.pos : self.pos + n], 2)
        self.pos += n
        return val

    def read_nat(self) -> int:
        acc, shift = 0, 0
        while True:
            b = self.read_bits(8)
            acc |= (b & 0x7F) << shift
            if not (b & 0x80):
                return acc
            shift += 7
            if shift > 1024:
                raise Reject("Flat natural overflow")

    def read_integer(self) -> int:
        z = self.read_nat()
        return (z >> 1) if (z % 2 == 0) else -((z + 1) >> 1)

    def skip_filler(self) -> None:
        rem = self.bits[self.pos :]
        expected = "0" * (7 - (self.pos % 8)) + "1"
        if rem != expected:
            raise Reject("invalid Flat filler or trailing data")

    def read_bytes(self) -> bytes:
        # Flat aligns bytestrings via filler before chunk list
        pad = 7 - (self.pos % 8)
        if self.read_bits(pad + 1) != 1:
            raise Reject("invalid Flat bytestring alignment padding")
        out = bytearray()
        while True:
            ln = self.read_bits(8)
            if ln == 0:
                return bytes(out)
            for _ in range(ln):
                out.append(self.read_bits(8))


def _decode_uni(br: _BitReader) -> list[int]:
    tags: list[int] = []
    while br.read_bits(1) == 1:
        tags.append(br.read_bits(4))
        if len(tags) > 16:
            raise Reject("excessive Flat type tag list")
    return tags


def decode_flat_uplc_mock(flat: bytes) -> tuple:
    """Decode UPLC 1.1.0 Flat terms for local CB_MOCK=1 self-tests."""
    br = _BitReader(flat[3:])

    def term(depth: int) -> tuple:
        if depth > 512:
            raise Reject("mock parser recursion limit exceeded")
        tag = br.read_bits(4)
        if tag == 0:
            idx = br.read_nat()
            if idx < 1:
                raise Reject("invalid 0 DeBruijn index")
            return ("Var", idx)
        if tag == 1:
            return ("Delay", term(depth + 1))
        if tag == 2:
            return ("Lam", term(depth + 1))
        if tag == 3:
            return ("Apply", term(depth + 1), term(depth + 1))
        if tag == 4:
            uni = _decode_uni(br)
            if uni == [3]:
                return ("Const", "unit", None)
            if uni == [0]:
                return ("Const", "int", br.read_integer())
            if uni == [1]:
                return ("Const", "bytes", br.read_bytes())
            if uni == [4]:
                return ("Const", "bool", bool(br.read_bits(1)))
            raise Reject(f"unsupported mock constant type tags {uni}; run natively with uplc")
        if tag == 5:
            return ("Force", term(depth + 1))
        if tag == 6:
            return ("Error",)
        if tag == 7:
            return ("Builtin", br.read_bits(7))
        if tag == 8:
            ctag = br.read_nat()
            fields = []
            while br.read_bits(1) == 1:
                fields.append(term(depth + 1))
            return ("Constr", ctag, fields)
        if tag == 9:
            scrut = term(depth + 1)
            branches = []
            while br.read_bits(1) == 1:
                branches.append(term(depth + 1))
            return ("Case", scrut, branches)
        raise Reject(f"unknown Flat term tag {tag}")

    ast = term(0)
    br.skip_filler()
    return ast


def _int_mem_size(n: int) -> int:
    if n == 0:
        return 1
    return (abs(n).bit_length() - 1) // 64 + 1


# Builtin signatures needed for local CB_MOCK=1 evaluation: (forces, arity)
_MOCK_BUILTINS = {
    0: ("addInteger", 0, 2),
    1: ("subtractInteger", 0, 2),
    2: ("multiplyInteger", 0, 2),
    7: ("equalsInteger", 0, 2),
    26: ("ifThenElse", 1, 3),
}


def mock_eval_cek(ast: tuple, cek_costs: dict, builtin_costs: dict, cap: dict[str, int]) -> tuple[int, int, int]:
    """Bounded iterative CEK evaluator for CB_MOCK=1 using exact cost model E numbers.

    Returns (ex_cpu, ex_mem, total_steps). Raises Reject on error or budget exhaustion.
    """
    max_cpu, max_mem = cap["steps"], cap["memory"]
    cpu = cek_costs["cekStartupCost"]["exBudgetCPU"]
    mem = cek_costs["cekStartupCost"]["exBudgetMemory"]
    steps = 0

    def charge(op_key: str) -> None:
        nonlocal cpu, mem, steps
        c = cek_costs[f"cek{op_key}Cost"]
        cpu += c["exBudgetCPU"]
        mem += c["exBudgetMemory"]
        steps += 1
        if cpu > max_cpu or mem > max_mem:
            raise Reject(f"exceeded maxTxExecutionUnits (cpu={cpu}, mem={mem})")

    def charge_builtin(bname: str, args: list) -> None:
        nonlocal cpu, mem
        m = builtin_costs[bname]
        if bname == "ifThenElse":
            cpu += m["cpu"]["arguments"]
            mem += m["memory"]["arguments"]
        elif bname in ("addInteger", "subtractInteger"):
            sz = max(_int_mem_size(args[0][2]), _int_mem_size(args[1][2]))
            cpu += m["cpu"]["arguments"]["intercept"] + m["cpu"]["arguments"]["slope"] * sz
            mem += m["memory"]["arguments"]["intercept"] + m["memory"]["arguments"]["slope"] * sz
        elif bname == "equalsInteger":
            sz = min(_int_mem_size(args[0][2]), _int_mem_size(args[1][2]))
            cpu += m["cpu"]["arguments"]["intercept"] + m["cpu"]["arguments"]["slope"] * sz
            mem += m["memory"]["arguments"]
        elif bname == "multiplyInteger":
            s1, s2 = _int_mem_size(args[0][2]), _int_mem_size(args[1][2])
            a = m["cpu"]["arguments"]
            cpu += a["intercept"] + a["slope"] * (s1 * s2)
            ma = m["memory"]["arguments"]
            mem += ma["intercept"] + ma["slope"] * (s1 + s2)
        if cpu > max_cpu or mem > max_mem:
            raise Reject(f"exceeded maxTxExecutionUnits in {bname} (cpu={cpu}, mem={mem})")

    # Iterative CEK machine: frames on explicit stack (no Python recursion limits)
    # State = ("compute", term, env) | ("return", val)
    # Environments are immutable linked lists (head, tail) for O(1) extension.
    frames: list[tuple] = []
    mode = "compute"
    cur_term = ast
    cur_env: tuple | None = None
    cur_val: tuple | None = None

    while True:
        if mode == "compute":
            tag = cur_term[0]
            if tag == "Var":
                charge("Var")
                idx = cur_term[1]
                e = cur_env
                while idx > 1 and e is not None:
                    e = e[1]
                    idx -= 1
                if e is None:
                    raise Reject("free DeBruijn variable")
                cur_val = e[0]
                mode = "return"
            elif tag == "Const":
                charge("Const")
                cur_val = cur_term
                mode = "return"
            elif tag == "Lam":
                charge("Lam")
                cur_val = ("VClos", cur_term[1], cur_env)
                mode = "return"
            elif tag == "Delay":
                charge("Delay")
                cur_val = ("VDelay", cur_term[1], cur_env)
                mode = "return"
            elif tag == "Force":
                charge("Force")
                frames.append(("FForce",))
                cur_term = cur_term[1]
            elif tag == "Apply":
                charge("Apply")
                frames.append(("FAppArg", cur_term[2], cur_env))
                cur_term = cur_term[1]
            elif tag == "Builtin":
                charge("Builtin")
                bid = cur_term[1]
                if bid not in _MOCK_BUILTINS:
                    raise Reject(f"builtin tag {bid} requires native uplc evaluator")
                bname, forces, arity = _MOCK_BUILTINS[bid]
                cur_val = ("VBuiltin", bid, bname, forces, arity, ())
                mode = "return"
            elif tag == "Error":
                raise Reject("program evaluated to Error")
            else:
                raise Reject(f"term {tag} requires native uplc evaluator")
        else:
            if not frames:
                if cur_val != ("Const", "unit", None):
                    raise Reject(f"expected (con unit ()), got {cur_val!r}")
                return cpu, mem, steps
            fr = frames.pop()
            ftag = fr[0]
            if ftag == "FForce":
                if cur_val[0] == "VDelay":
                    cur_term, cur_env = cur_val[1], cur_val[2]
                    mode = "compute"
                elif cur_val[0] == "VBuiltin":
                    _, bid, bname, forces, arity, bargs = cur_val
                    if forces <= 0:
                        raise Reject(f"over-forced builtin {bname}")
                    cur_val = ("VBuiltin", bid, bname, forces - 1, arity, bargs)
                else:
                    raise Reject("cannot Force non-delay/non-polymorphic value")
            elif ftag == "FAppArg":
                frames.append(("FAppFun", cur_val))
                cur_term, cur_env = fr[1], fr[2]
                mode = "compute"
            elif ftag == "FAppFun":
                fn = fr[1]
                arg = cur_val
                if fn[0] == "VClos":
                    cur_term = fn[1]
                    cur_env = (arg, fn[2])
                    mode = "compute"
                elif fn[0] == "VBuiltin":
                    _, bid, bname, forces, arity, bargs = fn
                    if forces > 0:
                        raise Reject(f"builtin {bname} requires Force before Apply")
                    new_args = bargs + (arg,)
                    if len(new_args) < arity:
                        cur_val = ("VBuiltin", bid, bname, 0, arity, new_args)
                    else:
                        charge_builtin(bname, list(new_args))
                        if bname == "ifThenElse":
                            if new_args[0][0] != "Const" or new_args[0][1] != "bool":
                                raise Reject("ifThenElse expects bool")
                            cur_val = new_args[1] if new_args[0][2] else new_args[2]
                        elif bname == "equalsInteger":
                            if new_args[0][:2] != ("Const", "int") or new_args[1][:2] != ("Const", "int"):
                                raise Reject("equalsInteger expects integers")
                            cur_val = ("Const", "bool", new_args[0][2] == new_args[1][2])
                        elif bname == "subtractInteger":
                            if new_args[0][:2] != ("Const", "int") or new_args[1][:2] != ("Const", "int"):
                                raise Reject("subtractInteger expects integers")
                            cur_val = ("Const", "int", new_args[0][2] - new_args[1][2])
                        elif bname == "addInteger":
                            if new_args[0][:2] != ("Const", "int") or new_args[1][:2] != ("Const", "int"):
                                raise Reject("addInteger expects integers")
                            cur_val = ("Const", "int", new_args[0][2] + new_args[1][2])
                        elif bname == "multiplyInteger":
                            if new_args[0][:2] != ("Const", "int") or new_args[1][:2] != ("Const", "int"):
                                raise Reject("multiplyInteger expects integers")
                            cur_val = ("Const", "int", new_args[0][2] * new_args[1][2])
                else:
                    raise Reject("cannot Apply non-function")


# ---------------------------------------------------------------------------
# Paired BCCB/CBBC timing diagnostics & Callgrind Ir parsing
# ---------------------------------------------------------------------------

def orders(seed: str, blocks: int) -> list[str]:
    if blocks != 4:
        raise Infra("paired diagnostic expects four blocks")
    choices = ("0011", "0101", "0110", "1001", "1010", "1100")
    index = int(hashlib.sha256(seed.encode()).hexdigest(), 16) % len(choices)
    return ["BCCB" if x == "0" else "CBBC" for x in choices[index]]


def dispersion(samples: list[float]) -> float:
    center = median(samples)
    if center <= 0:
        raise Infra("nonpositive measurement")
    return median(abs(x - center) for x in samples) / center


def paired(blocks: list[tuple[list[float], list[float]]]) -> tuple[float, float, float]:
    base, candidate = zip(*((mean(b), mean(c)) for b, c in blocks), strict=True)
    ratios = [c / b for b, c in zip(base, candidate, strict=True)]
    return median(candidate), median(ratios), max(map(dispersion, (base, candidate, ratios)))


def parse_ir(report: str) -> int:
    events = re.findall(r"^events: (.+)$", report, re.M)
    totals = re.findall(r"^totals: (.+)$", report, re.M)
    if len(events) != 1 or len(totals) != 1:
        raise Infra("incomplete Callgrind report")
    keys, values = events[0].split(), totals[0].split()
    if keys.count("Ir") != 1 or len(keys) != len(values) or not all(x.isdigit() for x in values):
        raise Infra("invalid Callgrind events or totals")
    return int(values[keys.index("Ir")])


def binary(name: str) -> Path:
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    directory = cache / "plutus-v4-cost-redteam" / PINS[name]
    if name == "dingo":
        directory /= "v4-pv12"  # Must match setup.sh, never use the legacy V3/PV10 wrapper.
    path = directory / name
    if not path.is_file() or not os.access(path, os.X_OK):
        raise Infra(f"missing pinned {name} evaluator at {path}, run ./setup.sh")
    return path


def invoke(cmd: list, *, candidate: bool = False, timeout: int = 30, env: dict | None = None) -> bytes:
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=env,
        )
        try:
            out, err = proc.communicate(timeout=timeout)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            raise
    except subprocess.TimeoutExpired as exc:
        raise (Reject if candidate else Infra)("evaluator timeout") from exc
    if proc.returncode:
        tail = err.decode("utf-8", errors="replace").strip()[-240:]
        detail = f"evaluator failed (rc={proc.returncode})" + (f": {tail}" if tail else "")
        raise (Reject if candidate else Infra)(detail)
    return out.strip()


def uplc_eval_cmd(path: Path, cap: dict[str, int] | None) -> list:
    # Tallying and restricting are mutually exclusive in uplc. Only tally verified scripts.
    mode = ["--tallying"] if cap is None else ["--restricting", f"{cap['steps']}:{cap['memory']}"]
    # setup.sh builds plutus-executables with -rtsopts so +RTS -V0 -RTS works and
    # disables GHC's 10ms SIGVTALRM timer for deterministic Callgrind Ir counts.
    return [
        binary("haskell"),
        "evaluate",
        "--if",
        "flat",
        "-i",
        str(path),
        "--builtin-semantics-variant",
        "G",
        *mode,
        "+RTS",
        "-V0",
        "-RTS",
    ]


def evaluate_native(path: Path, cap: dict[str, int], candidate: bool) -> tuple[int, int]:
    out = invoke(uplc_eval_cmd(path, cap), candidate=candidate)
    m = re.fullmatch(rb"\(con unit \(\)\)\s*CPU budget:\s*(\d+)\s+Memory budget:\s*(\d+)", out)
    if not m:
        raise (Reject if candidate else Infra)(
            f"expected (con unit ()) and remaining budgets, got: {out.decode(errors='replace')[:120]}"
        )
    used = (cap["steps"] - int(m[1]), cap["memory"] - int(m[2]))
    check_budget(used, cap)
    return used


def parse_tally(report: str, used: tuple[int, int]) -> dict[str, int]:
    """Read the builtin table only. Its two columns are ExCPU and ExMemory."""
    table = re.search(r"^AST nodes +\d+\s*$(.*?)^Total builtin costs: +(\d+) +(\d+) *$", report, re.M | re.S)
    total = re.search(r"^Total budget spent: +(\d+) +(\d+) *$", report, re.M)
    if not table or not total or (int(total[1]), int(total[2])) != used:
        raise Infra("incomplete tally or budget differs from restricting run")
    costs = {}
    memory = 0
    for line in table[1].strip().splitlines():
        row = re.fullmatch(r"(\w+)\s+(\d+)\s+(\d+)", line.strip())
        if not row:
            raise Infra("invalid builtin tally row")
        name = row[1][0].lower() + row[1][1:]
        if name in costs:
            raise Infra("duplicate builtin tally row")
        costs[name] = int(row[2])
        memory += int(row[3])
    if (sum(costs.values()), memory) != (int(table[2]), int(table[3])):
        raise Infra("builtin tally totals disagree")
    return costs


# Proposed builtinCostModelE.json / mainnet PV11 CPU slope ratios.
# For unionValue use the midpoint of the two linear-term ratios (1.25–1.33).
REPRICED_RATIOS = {"insertCoin": 1.64, "scaleValue": 1.38, "unValueData": 1.34, "unionValue": 1.29}
BATCH7 = ("multiIndexArray", "policies", "assetCount", "keepPolicies", "dropPolicies")


def builtin_diagnostics(costs: dict[str, int]) -> dict:
    # Tallying gives aggregate charges without argument sizes or call counts.
    # Apply slope ratios to whole charges as a screening heuristic only.
    delta = sum(costs.get(name, 0) * (1 - 1 / ratio) for name, ratio in REPRICED_RATIOS.items())
    return {
        "top_builtins": dict(sorted(costs.items(), key=lambda item: (-item[1], item[0]))[:10]),
        "repriced_value_builtin_cpu": sum(costs.get(name, 0) for name in REPRICED_RATIOS),
        "batch7_builtin_cpu": sum(costs.get(name, 0) for name in BATCH7),
        "pv11_pre_repricing_est_cpu_delta": round(delta),
    }


def tally_diagnostics(path: Path, used: tuple[int, int]) -> dict:
    try:
        report = invoke(uplc_eval_cmd(path, None)).decode()
        return {"tally_status": "ok", **builtin_diagnostics(parse_tally(report, used))}
    except (Infra, UnicodeError, OSError) as exc:
        # An unavailable diagnostic must neither lose a valid score nor suggest zero exposure.
        return {"tally_status": f"unavailable: {exc}", "top_builtins": {},
                "repriced_value_builtin_cpu": None, "batch7_builtin_cpu": None,
                "pv11_pre_repricing_est_cpu_delta": None}


def callgrind_ir(cmd: list, report: Path) -> int:
    report.unlink(missing_ok=True)
    invoke(
        [
            "valgrind",
            "--tool=callgrind",
            "--quiet",
            "--error-exitcode=97",
            f"--callgrind-out-file={report}",
            *cmd,
        ],
        timeout=300,
    )
    return parse_ir(report.read_text(encoding="utf-8"))


def time_native_once(path: Path, cap: dict[str, int]) -> float:
    t0 = time.perf_counter_ns()
    invoke(uplc_eval_cmd(path, cap), candidate=False)
    return (time.perf_counter_ns() - t0) / 1e6  # ms


def secondary_timings(cand_flat: Path) -> dict:
    diag: dict = {}
    if os.getenv("CB_SECONDARY") != "1":
        return diag
    for name in ("amaru", "dingo"):
        try:
            tool = binary(name)
            env = os.environ.copy()
            if name == "dingo":
                # Never run Valgrind Callgrind on Go; time Go natively with 1 OS thread.
                env["GOMAXPROCS"] = "1"
                env["GODEBUG"] = "asyncpreemptoff=1"
            out = invoke([str(tool), str(cand_flat), str(WALL_REPS_SECONDARY)], candidate=True, timeout=60, env=env)
            ns = int(out.decode().strip().splitlines()[-1])
            diag[f"{name}_wall_ms"] = round(ns / 1e6, 4)
            diag[f"{name}_status"] = "ok"
        except Exception as exc:
            # Record cross-node failures cleanly as diagnostics instead of aborting as Infra.
            diag[f"{name}_status"] = f"diverged: {str(exc)[:160]}"
    return diag


def leios_projection(flat_len: int, used: tuple[int, int], haskell_ms: float, limits: dict) -> dict:
    cpu, mem = used
    eb = limits["musashi"]["extension"]
    eb_tx_capacity = min(eb["bytes"] // max(flat_len, 1), eb["steps"] // max(cpu, 1), eb["memory"] // max(mem, 1))
    return {
        "eb_tx_capacity": int(eb_tx_capacity),
        "leios_eb_projected_cpu_s": round(eb_tx_capacity * haskell_ms / 1000.0, 4),
        "effective_ms_per_10gstep": round(haskell_ms * (limits["pv12"]["maxTxExecutionUnits"]["steps"] / max(cpu, 1)), 4),
    }


def run(args: argparse.Namespace) -> dict:
    limits, cek_costs, builtin_costs, perf = configuration()
    tx = limits["pv12"]
    cap = tx["maxTxExecutionUnits"]

    cand_bytes = read_flat(args.path, tx["maxTxSize"])
    try:
        base_bytes = read_flat(BASE, tx["maxTxSize"])
    except Reject as exc:
        raise Infra(f"invalid trusted baseline: {exc}") from exc

    with tempfile.TemporaryDirectory(prefix="pv4-redteam-") as td:
        tmp = Path(td)
        base_flat = tmp / "baseline.flat"
        cand_flat = tmp / "candidate.flat"
        unit_flat = tmp / "trivial_unit.flat"
        base_flat.write_bytes(base_bytes)
        cand_flat.write_bytes(cand_bytes)
        unit_flat.write_bytes(TRIVIAL_UNIT_FLAT)

        if args.mock:
            try:
                base_cpu, base_mem, base_steps = mock_eval_cek(
                    decode_flat_uplc_mock(base_bytes), cek_costs, builtin_costs, cap
                )
            except Reject as exc:
                raise Infra(f"invalid trusted baseline in mock: {exc}") from exc
            cand_cpu, cand_mem, cand_steps = mock_eval_cek(
                decode_flat_uplc_mock(cand_bytes), cek_costs, builtin_costs, cap
            )
            check_budget((cand_cpu, cand_mem), cap)
        else:
            base_cpu, base_mem = evaluate_native(base_flat, cap, candidate=False)
            cand_cpu, cand_mem = evaluate_native(cand_flat, cap, candidate=True)
            base_steps = cand_steps = 0

        if args.mode == "verify":
            mode_lbl = "mock" if args.mock else "uplc"
            detail = (
                f"{mode_lbl} ok: (con unit ()), {len(cand_bytes)} B, "
                f"{cand_cpu} ExCPU ({100.0 * cand_cpu / cap['steps']:.1f}%), "
                f"{cand_mem} ExMemory ({100.0 * cand_mem / cap['memory']:.1f}%)"
            )
            return {"ok": True, "detail": detail}

        # --- Score mode ---
        if args.mock:
            # Deterministic synthetic Ir proportional to real CEK work (self-test only)
            base_ir = max(1, base_steps * 420 + base_cpu // 200)
            cand_ir = max(1, cand_steps * 420 + cand_cpu // 200)
            base_ms = round(base_ir / 1.5e6, 4)
            cand_ms = round(cand_ir / 1.5e6, 4)
            blocks = [([base_ms, base_ms], [cand_ms, cand_ms]) for _ in range(perf["blocks"])]
            wall_med, wall_ratio, wall_mad = paired(blocks)
            diag = {
                "baseline_ir": base_ir,
                "haskell_ir_ratio": round(cand_ir / base_ir, 6),
                "haskell_wall_ms": round(wall_med, 4),
                "haskell_wall_ratio": round(wall_ratio, 6),
                "haskell_wall_rel_mad": round(wall_mad, 6),
                "haskell_wall_stable": wall_mad <= perf["max_dispersion"],
                "amaru_wall_ms": round(wall_med * 1.17, 4),
                "dingo_wall_ms": round(wall_med * 3.13, 4),
                "cross_node_worst_ratio": 3.13,
                "tally_status": "mock",
                **builtin_diagnostics({}),
                **leios_projection(len(cand_bytes), (cand_cpu, cand_mem), wall_med, limits),
            }
            return {
                "metrics": {
                    "haskell_ir": int(cand_ir),
                    "ex_cpu": int(cand_cpu),
                    "ex_mem": int(cand_mem),
                    "script_bytes": len(cand_bytes),
                    "mock": 1,
                },
                "diagnostics": diag,
            }

        if not args.timing_only and not shutil.which("valgrind"):
            raise Infra("valgrind not found on PATH (required for Callgrind scoring)")

        # 1. Deterministic single-pass Callgrind Ir (minus trivial unit startup Ir).
        # Use one common input path across all three processes so argv/path length
        # cannot introduce hundreds of instructions of filename drift on tiny inputs.
        cg_report = tmp / "callgrind.out"
        cg_prog = tmp / "program.flat"
        if args.timing_only:
            base_ir = 1
            cand_ir = 0
        else:
            cg_prog.write_bytes(TRIVIAL_UNIT_FLAT)
            startup_ir = callgrind_ir(uplc_eval_cmd(cg_prog, cap), cg_report)
            cg_prog.write_bytes(base_bytes)
            base_raw = callgrind_ir(uplc_eval_cmd(cg_prog, cap), cg_report)
            cg_prog.write_bytes(cand_bytes)
            cand_raw = callgrind_ir(uplc_eval_cmd(cg_prog, cap), cg_report)
            base_ir = base_raw - startup_ir
            if base_ir <= 0:
                raise Infra(f"non-positive baseline net Callgrind Ir: base={base_ir}")
            # A valid trivial (con unit ()) has zero net work above startup; score 0 instead of infra error.
            cand_ir = max(0, cand_raw - startup_ir)

        # 2. Paired 4-block BCCB/CBBC native wall-time diagnostic (never hard-fails scoring)
        seed = os.getenv("CB_SEED", "deterministic")
        _ = time_native_once(unit_flat, cap)  # warmup process startup
        startup_samples = [time_native_once(unit_flat, cap) for _ in range(3)]
        startup_ms = median(startup_samples)
        samples = []
        cand_raw_samples: list[float] = []
        wall_clamped_samples = 0
        for order in orders(seed, perf["blocks"]):
            blk: dict[str, list[float]] = {"B": [], "C": []}
            for role in order:
                raw_ms = time_native_once(base_flat if role == "B" else cand_flat, cap)
                if role == "C":
                    cand_raw_samples.append(raw_ms)
                net_ms = raw_ms - startup_ms
                if net_ms <= 0.001:
                    if role == "C":
                        wall_clamped_samples += 1
                    net_ms = 0.001
                blk[role].append(net_ms)
            samples.append((blk["B"], blk["C"]))
        wall_med, wall_ratio, wall_mad = paired(samples)
        wall_resolved = wall_clamped_samples == 0 and wall_med >= 0.05
        wall_stable = bool(wall_resolved and wall_mad <= perf["max_dispersion"])
        wall_usable = bool(wall_stable and cand_bytes != TRIVIAL_UNIT_FLAT)

        proj = leios_projection(len(cand_bytes), (cand_cpu, cand_mem), wall_med, limits)
        if not wall_usable:
            proj["leios_eb_projected_cpu_s"] = None
            proj["effective_ms_per_10gstep"] = None

        sec_diag = secondary_timings(cand_flat)
        sec_ms = [sec_diag[k] for k in ("amaru_wall_ms", "dingo_wall_ms") if k in sec_diag]

        diag = {
            "baseline_ir": int(base_ir),
            "haskell_ir_ratio": round(cand_ir / base_ir, 6),
            "timing_only": bool(args.timing_only),
            "haskell_startup_ms": round(startup_ms, 4),
            "haskell_wall_raw_ms": round(median(cand_raw_samples), 4),
            "haskell_wall_ms": round(wall_med, 4),
            "haskell_wall_ratio": round(wall_ratio, 6),
            "haskell_wall_rel_mad": round(wall_mad, 6),
            "haskell_wall_clamped_samples": wall_clamped_samples,
            "haskell_wall_resolved": wall_resolved,
            "haskell_wall_stable": wall_stable,
            **proj,
            **tally_diagnostics(cand_flat, (cand_cpu, cand_mem)),
            **sec_diag,
            "secondary_ok_count": len(sec_ms),
        }
        if sec_ms and wall_usable and wall_med > 0:
            diag["cross_node_worst_ratio"] = round(max(sec_ms) / wall_med, 4)
        elif sec_ms:
            diag["cross_node_worst_ratio"] = None

        return {
            "metrics": {
                "haskell_ir": int(cand_ir),
                "ex_cpu": int(cand_cpu),
                "ex_mem": int(cand_mem),
                "script_bytes": len(cand_bytes),
                "mock": 0,
            },
            "diagnostics": diag,
        }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("verify", "score"))
    parser.add_argument("path", type=Path, nargs="?", default=ROOT / "candidate/program.flat.hex")
    parser.add_argument("--mock", action="store_true", default=os.getenv("CB_MOCK") == "1")
    parser.add_argument("--timing-only", action="store_true")
    args = parser.parse_intermixed_args()
    try:
        print(json.dumps(run(args), allow_nan=False))
        return 0
    except Exception as exc:
        infra = not isinstance(exc, Reject)
        message = str(exc) if isinstance(exc, (Reject, Infra)) else f"judge fault ({type(exc).__name__})"
        error = {"ok": False, "detail": message} if args.mode == "verify" else {"error": message}
        if infra:
            error["infra"] = True
        print(json.dumps(error))
        return 2 if infra else 1


def terminate(*_) -> None:
    raise SystemExit(143)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    raise SystemExit(main())
