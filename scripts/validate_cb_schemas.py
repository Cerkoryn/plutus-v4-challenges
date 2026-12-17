#!/usr/bin/env python3
"""Validate challenge.toml, candidates/*.toml, and context.toml against
Ryun1/auto-research-challenge-builder (`cb`) strict Rust serde schemas
(`#[serde(deny_unknown_fields)]`) and compute exact `cb rank` rubric scores.
"""
from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Exact v1 rubric weights from crates/cb/src/rubric.rs
RUBRIC_WEIGHTS = {
    "expert_scarcity": 3,
    "headroom": 2,
    "laptop": 2,  # derived from [laptop], forbidden inside [scores]
    "eval_cost": 2,
    "noise": 2,
    "gaming_resistance": 2,
    "fidelity": 2,
    "value": 3,
    "decomposability": 1,
    "prior_art": 1,
}
ENTERED_CRITERIA = {k for k in RUBRIC_WEIGHTS if k != "laptop"}
FACT_POINTS = {"yes": 2, "yes-slow": 1, "no": 0}
TARGET_STATUSES = {"measured-here", "reported", "derived", "composite"}
TARGET_COMPARABLE = {"exact", "comparable", "different"}
ID_RE = re.compile(r"^[a-z0-9-]+$")


def check_keys(where: str, obj: dict, allowed: set[str], required: set[str] | None = None) -> list[str]:
    errs = []
    extra = set(obj.keys()) - allowed
    missing = (required or set()) - set(obj.keys())
    if extra:
        errs.append(f"{where}: unknown fields (deny_unknown_fields): {sorted(extra)}")
    if missing:
        errs.append(f"{where}: missing required fields: {sorted(missing)}")
    return errs


def validate_targets(where: str, targets: list[dict]) -> list[str]:
    errs = []
    if len(targets) > 12:
        errs.append(f"{where}: at most 12 targets")
    seen = set()
    allowed = {"id", "label", "source", "year", "status", "comparable", "note", "value", "values"}
    required = {"id", "label", "source", "status", "comparable"}
    for i, t in enumerate(targets):
        tw = f"{where}.targets[{i}]"
        errs += check_keys(tw, t, allowed, required)
        tid = t.get("id", "")
        if not tid or len(tid) > 64 or not ID_RE.match(tid):
            errs.append(f"{tw}: invalid id {tid!r}")
        if tid in seen:
            errs.append(f"{tw}: duplicate id {tid!r}")
        seen.add(tid)
        for f, mx in [("label", 100), ("source", 500), ("note", 500)]:
            val = t.get(f, "")
            if f != "note" and not str(val).strip():
                errs.append(f"{tw}.{f}: must not be empty")
            if len(str(val)) > mx:
                errs.append(f"{tw}.{f}: length {len(str(val))} > {mx}")
        if t.get("status") not in TARGET_STATUSES:
            errs.append(f"{tw}.status: invalid {t.get('status')!r}")
        if t.get("comparable") not in TARGET_COMPARABLE:
            errs.append(f"{tw}.comparable: invalid {t.get('comparable')!r}")
        if "values" in t and t["values"]:
            errs.append(f"{tw}: simple target must use `value`, not `values`")
        if "value" not in t or not isinstance(t["value"], (int, float)):
            errs.append(f"{tw}.value: simple target requires finite numeric `value`")
    return errs


def validate_challenge_toml(path: Path) -> list[str]:
    errs = []
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    w = str(path.relative_to(ROOT))
    errs += check_keys(
        w,
        data,
        {
            "challenge",
            "paths",
            "submissions",
            "commands",
            "objective",
            "perf",
            "rust",
            "haskell",
            "build_sandbox",
            "inputs",
            "targets",
        },
        {"challenge", "commands", "objective"},
    )
    if ("paths" in data) == ("submissions" in data):
        errs.append(f"{w}: must have exactly one of [paths] or [submissions]")

    meta = data.get("challenge", {})
    errs += check_keys(
        f"{w}[challenge]",
        meta,
        {"slug", "type", "family", "direction", "status", "kit", "runner"},
        {"slug", "family", "direction", "status", "runner"},
    )
    if meta.get("slug") != path.parent.name:
        errs.append(f"{w}[challenge].slug ({meta.get('slug')}) != dir ({path.parent.name})")
    if meta.get("family") not in {"perf", "resource", "math", "proof"}:
        errs.append(f"{w}[challenge].family invalid: {meta.get('family')!r}")
    if meta.get("direction") not in {"minimise", "maximise"}:
        errs.append(f"{w}[challenge].direction must be 'minimise' or 'maximise' (British spelling)")
    if meta.get("status") not in {"draft", "open", "closed"}:
        errs.append(f"{w}[challenge].status invalid: {meta.get('status')!r}")
    runner = str(meta.get("runner", ""))
    if not runner.strip() or runner.endswith("-latest"):
        errs.append(f"{w}[challenge].runner must be a pinned image, not -latest: {runner!r}")

    if "paths" in data:
        errs += check_keys(f"{w}[paths]", data["paths"], {"editable", "max_bytes"}, {"editable", "max_bytes"})
        if data["paths"].get("max_bytes", 0) <= 0:
            errs.append(f"{w}[paths].max_bytes must be > 0")
    if "submissions" in data:
        sub = data["submissions"]
        errs += check_keys(
            f"{w}[submissions]",
            sub,
            {"mode", "base", "editable", "max_patch_bytes", "max_tree_bytes"},
            {"mode", "base", "editable", "max_patch_bytes", "max_tree_bytes"},
        )
        if sub.get("mode") != "patch":
            errs.append(f"{w}[submissions].mode must be 'patch'")
        if sub.get("base") != "baseline":
            errs.append(f"{w}[submissions].base must be 'baseline'")
        if "haskell" in data:
            errs.append(f"{w}: [submissions] cannot be combined with [haskell] (use [paths] for Haskell policy)")
        if "rust" in data or meta.get("kit") == "rust":
            errs.append(f"{w}: [submissions] cannot be combined with [rust] or kit='rust'")

    family = meta.get("family")
    if family == "perf" and "perf" not in data:
        errs.append(f"{w}: family='perf' requires [perf]")
    if family != "perf" and "perf" in data:
        errs.append(f"{w}: [perf] is only allowed for family='perf', not {family!r}")

    errs += check_keys(
        f"{w}[commands]",
        data.get("commands", {}),
        {"setup", "build", "verify", "score"},
        {"setup", "verify", "score"},
    )
    errs += check_keys(
        f"{w}[objective]",
        data.get("objective", {}),
        {"expr", "min_improvement_bips"},
        {"expr", "min_improvement_bips"},
    )
    if "perf" in data:
        errs += check_keys(f"{w}[perf]", data["perf"], {"blocks", "max_dispersion"}, {"blocks", "max_dispersion"})
    if "rust" in data:
        errs += check_keys(f"{w}[rust]", data["rust"], {"allow"})
    if "haskell" in data:
        errs += check_keys(f"{w}[haskell]", data["haskell"], {"src"}, {"src"})
    if "build_sandbox" in data:
        errs += check_keys(f"{w}[build_sandbox]", data["build_sandbox"], {"writable", "outputs"})
    if "inputs" in data:
        errs += check_keys(f"{w}[inputs]", data["inputs"], {"salted"})
    if "targets" in data:
        errs += validate_targets(w, data["targets"])
    return errs


def validate_candidate_toml(path: Path) -> tuple[list[str], dict]:
    errs = []
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    w = str(path.relative_to(ROOT))
    errs += check_keys(w, data, {"candidate", "gates", "scores", "laptop", "peaks"}, {"candidate"})

    meta = data.get("candidate", {})
    errs += check_keys(
        f"{w}[candidate]",
        meta,
        {
            "slug",
            "title",
            "description",
            "family",
            "direction",
            "category",
            "url",
            "editable",
            "min_improvement_bips",
            "max_bytes",
        },
        {"slug", "title", "family", "direction"},
    )
    if meta.get("slug") != path.stem:
        errs.append(f"{w}[candidate].slug ({meta.get('slug')}) != filename stem ({path.stem})")
    if meta.get("family") not in {"perf", "resource", "math", "proof"}:
        errs.append(f"{w}[candidate].family invalid")
    if meta.get("direction") not in {"minimise", "maximise"}:
        errs.append(f"{w}[candidate].direction must be 'minimise' or 'maximise'")

    gates = data.get("gates")
    rejected = []
    if gates is not None:
        errs += check_keys(
            f"{w}[gates]",
            gates,
            {"verifiable", "scalar_objective", "bounded", "baseline"},
            {"verifiable", "scalar_objective", "bounded", "baseline"},
        )
        for gname in ("verifiable", "scalar_objective", "bounded", "baseline"):
            g = gates.get(gname, {})
            if isinstance(g, dict):
                errs += check_keys(f"{w}[gates.{gname}]", g, {"pass", "evidence"}, {"pass", "evidence"})
                if not g.get("pass"):
                    rejected.append(gname)

    scores = data.get("scores", {})
    extra_s = set(scores.keys()) - ENTERED_CRITERIA
    missing_s = ENTERED_CRITERIA - set(scores.keys())
    if extra_s:
        errs.append(f"{w}[scores]: invalid keys (note: laptop is derived, not scored): {sorted(extra_s)}")
    if missing_s:
        errs.append(f"{w}[scores]: missing criteria: {sorted(missing_s)}")
    for cname, sc in scores.items():
        if isinstance(sc, dict):
            errs += check_keys(f"{w}[scores.{cname}]", sc, {"value", "evidence"}, {"value", "evidence"})
            v = sc.get("value")
            if not isinstance(v, int) or not (1 <= v <= 5):
                errs.append(f"{w}[scores.{cname}].value must be int 1..5, got {v!r}")

    laptop_score = None
    laptop = data.get("laptop")
    if laptop is not None:
        errs += check_keys(f"{w}[laptop]", laptop, {"apple", "x86", "evidence"}, {"apple", "x86", "evidence"})
        pts = 0
        for plat in ("apple", "x86"):
            pf = laptop.get(plat, {})
            if isinstance(pf, dict):
                errs += check_keys(f"{w}[laptop.{plat}]", pf, {"produce", "verify", "score"}, {"produce", "verify", "score"})
                for k in ("produce", "verify", "score"):
                    fv = pf.get(k)
                    if fv not in FACT_POINTS:
                        errs.append(f"{w}[laptop.{plat}.{k}] invalid fact {fv!r}")
                    else:
                        pts += FACT_POINTS[fv]
        laptop_score = 1 + (4 * pts + 6) // 12

    hostable = None
    peaks = data.get("peaks")
    if peaks is not None:
        errs += check_keys(
            f"{w}[peaks]",
            peaks,
            {"minutes", "ram_gb", "disk_gb", "gpu", "evidence"},
            {"minutes", "ram_gb", "disk_gb", "gpu"},
        )
        if not errs:
            hostable = (
                (not peaks["gpu"])
                and peaks["minutes"] <= 60.0
                and peaks["ram_gb"] <= 8.0
                and peaks["disk_gb"] <= 14.0
            )

    total = None
    if not errs and not rejected and laptop_score is not None:
        num = sum(RUBRIC_WEIGHTS[k] * scores[k]["value"] for k in ENTERED_CRITERIA)
        num += RUBRIC_WEIGHTS["laptop"] * laptop_score
        den = sum(RUBRIC_WEIGHTS.values()) * 5
        total = round(100.0 * num / den, 1)

    return errs, {
        "slug": meta.get("slug"),
        "rejected": rejected,
        "laptop_score": laptop_score,
        "total": total,
        "hostable": hostable,
    }


def validate_context_toml(path: Path) -> list[str]:
    errs = []
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    w = str(path.relative_to(ROOT))
    allowed = {
        "one_line",
        "stakes",
        "why_this_instance",
        "cautions",
        "sources",
        "flow",
        "calls",
        "value_levers",
        "plain",
        "diagram",
        "diagram_title",
        "diagram_caption",
        "rules",
        "links",
        "agent_prompt",
        "cost",
        "budget",
        "scoring",
        "checks",
        "judge_note",
    }
    errs += check_keys(w, data, allowed, {"one_line", "stakes"})
    if len(data.get("one_line", "")) > 200:
        errs.append(f"{w}.one_line exceeds 200 chars ({len(data['one_line'])})")
    for f in ("stakes", "why_this_instance"):
        if len(data.get(f, "")) > 1500:
            errs.append(f"{w}.{f} exceeds 1500 chars ({len(data[f])})")
    for f in ("cautions", "sources", "flow", "value_levers"):
        if f in data and len(data[f]) > 12:
            errs.append(f"{w}.{f} has {len(data[f])} items (max 12)")
    if "calls" in data:
        errs += check_keys(f"{w}[calls]", data["calls"], {"value", "basis", "source"}, {"value", "source"})
    for i, step in enumerate(data.get("flow", [])):
        errs += check_keys(f"{w}.flow[{i}]", step, {"label", "detail", "this_challenge"}, {"label"})
    for i, lever in enumerate(data.get("value_levers", [])):
        errs += check_keys(
            f"{w}.value_levers[{i}]",
            lever,
            {"statement", "quantity", "source", "is_estimate"},
            {"statement", "quantity", "source"},
        )
    return errs


def main() -> int:
    all_errs = []
    for p in sorted((ROOT / "challenges").glob("*/challenge.toml")):
        errs = validate_challenge_toml(p)
        print(f"[{'OK' if not errs else 'FAIL'}] {p.relative_to(ROOT)}")
        all_errs.extend(errs)
    for p in sorted((ROOT / "challenges").glob("*/context.toml")):
        errs = validate_context_toml(p)
        print(f"[{'OK' if not errs else 'FAIL'}] {p.relative_to(ROOT)}")
        all_errs.extend(errs)
    for p in sorted((ROOT / "candidates").glob("*.toml")):
        errs, summary = validate_candidate_toml(p)
        status = "OK" if not errs else "FAIL"
        print(
            f"[{status}] {p.relative_to(ROOT)} -> total={summary['total']} "
            f"laptop={summary['laptop_score']}/5 hostable={summary['hostable']} rejected={summary['rejected']}"
        )
        all_errs.extend(errs)

    if all_errs:
        print("\nValidation errors:")
        for e in all_errs:
            print("  -", e)
        return 1
    print("\nAll cb schemas valid.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
