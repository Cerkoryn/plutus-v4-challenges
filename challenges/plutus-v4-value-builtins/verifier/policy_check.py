#!/usr/bin/env python3
"""Python mirror of Ryun1/auto-research-challenge-builder's `haskellpolicy.rs`.

Allowlist-based Haskell source policy diffed per file against `baseline/`.
Lexes Haskell the way GHC does (comments, pragmas, strings, and char literals
are separated from code) before checking pragmas, LANGUAGE extensions, raw CPP
directives, imports, `foreign` declarations, and per-identifier `unsafe*`
token counts.
"""
from __future__ import annotations

import collections
import dataclasses
import pathlib
import re
import sys

SAFE_PRAGMAS = {
    "INLINE",
    "INLINABLE",
    "INLINEABLE",
    "NOINLINE",
    "OPAQUE",
    "SPECIALISE",
    "SPECIALIZE",
    "UNPACK",
    "NOUNPACK",
    "COMPLETE",
    "MINIMAL",
    "OVERLAPPING",
    "OVERLAPPABLE",
    "OVERLAPS",
    "INCOHERENT",
    "DEPRECATED",
    "WARNING",
    "SCC",
}

SAFE_EXTENSIONS = {
    "AllowAmbiguousTypes",
    "BangPatterns",
    "BinaryLiterals",
    "BlockArguments",
    "ConstraintKinds",
    "DataKinds",
    "DefaultSignatures",
    "DeriveAnyClass",
    "DeriveFoldable",
    "DeriveFunctor",
    "DeriveGeneric",
    "DeriveTraversable",
    "DerivingStrategies",
    "DerivingVia",
    "DuplicateRecordFields",
    "EmptyCase",
    "ExistentialQuantification",
    "FlexibleContexts",
    "FlexibleInstances",
    "FunctionalDependencies",
    "GADTs",
    "GeneralizedNewtypeDeriving",
    "InstanceSigs",
    "KindSignatures",
    "LambdaCase",
    "MultiParamTypeClasses",
    "MultiWayIf",
    "NamedFieldPuns",
    "NoStarIsType",
    "NumericUnderscores",
    "OverloadedRecordDot",
    "OverloadedStrings",
    "PatternGuards",
    "PatternSynonyms",
    "PolyKinds",
    "RankNTypes",
    "RecordWildCards",
    "ScopedTypeVariables",
    "StandaloneDeriving",
    "Strict",
    "StrictData",
    "TupleSections",
    "TypeApplications",
    "TypeData",
    "TypeFamilies",
    "TypeOperators",
    "UndecidableInstances",
    "ViewPatterns",
}

BASELINE_ONLY_EXTENSIONS = {
    "MagicHash",
    "UnboxedTuples",
    "UnboxedSums",
    "UnliftedNewtypes",
    "UnliftedDatatypes",
}

BANNED_EXTENSIONS = {
    "TemplateHaskell",
    "TemplateHaskellQuotes",
    "QuasiQuotes",
    "UnliftedFFITypes",
    "GHCForeignImportPrim",
    "ForeignFunctionInterface",
    "CApiFFI",
    "InterruptibleFFI",
    "StaticPointers",
    "PackageImports",
    "Unsafe",
    "Trustworthy",
}

BANNED_MODULES = (
    "GHC.Exts",
    "GHC.Prim",
    "GHC.Base",
    "GHC.Magic",
    "GHC.ST",
    "GHC.IO",
    "GHC.IORef",
    "GHC.Conc",
    "GHC.Ptr",
    "GHC.ForeignPtr",
    "GHC.Weak",
    "GHC.Stable",
    "GHC.StableName",
    "System.IO",
    "System.Process",
    "System.Environment",
    "System.Exit",
    "System.Posix",
    "System.Mem",
    "Data.IORef",
    "Debug.Trace",
    "Language.Haskell.TH",
    "Control.Concurrent",
    "Codec.CBOR.Magic",
)

SENSITIVE_PREFIXES = (
    "GHC",
    "Foreign",
    "System",
    "Unsafe",
    "Data.Primitive",
    "Control.Monad.ST",
    "Control.Exception",
    "Data.Array",
    "Codec.CBOR.Read",
    "Codec.CBOR.ByteArray",
    "PlutusPrelude",
)

SAFE_MODULES = {
    "Control.Applicative",
    "Control.Monad",
    "Data.Bits",
    "Data.Bool",
    "Data.Char",
    "Data.Coerce",
    "Data.Either",
    "Data.Foldable",
    "Data.Function",
    "Data.Functor",
    "Data.Int",
    "Data.Kind",
    "Data.List",
    "Data.List.NonEmpty",
    "Data.Maybe",
    "Data.Monoid",
    "Data.Ord",
    "Data.Proxy",
    "Data.Ratio",
    "Data.Semigroup",
    "Data.Traversable",
    "Data.Tuple",
    "Data.Void",
    "Data.Word",
    "Numeric.Natural",
}

COUNTED = {
    "runRW#",
    "realWorld#",
    "accursedUnutterablePerformIO",
    "inlinePerformIO",
}

_SYMBOLS = set("!#$%&*+./<=>?@\\^|-~:")


@dataclasses.dataclass
class Lexed:
    code: str
    pragmas: list[str]
    malformed: bool


def _is_ident(c: str) -> bool:
    return c.isalnum() or c in ("_", "'")


def _norm(s: str) -> str:
    return " ".join(s.split())


def _blank(c: str) -> str:
    return "\n" if c == "\n" else " "


def lex_haskell(src: str) -> Lexed:
    """Split Haskell source into blanked code and pragma bodies (GHC lexer rules)."""
    n = len(src)
    code: list[str] = []
    pragmas: list[str] = []
    malformed = False
    i = 0

    while i < n:
        c = src[i]
        # {-# pragma #-}
        if src.startswith("{-#", i):
            start = i + 3
            end = src.find("#-}", start)
            if end == -1:
                malformed = True
                end = n
                stop = n
            else:
                stop = end + 3
            pragmas.append(_norm(src[start:end]))
            code.extend(_blank(ch) for ch in src[i:stop])
            i = stop
            continue

        # {- nested comment -}
        if src.startswith("{-", i):
            depth = 0
            while i < n:
                if src.startswith("{-", i):
                    depth += 1
                    code.append("  ")
                    i += 2
                elif src.startswith("-}", i):
                    depth -= 1
                    code.append("  ")
                    i += 2
                    if depth == 0:
                        break
                else:
                    code.append(_blank(src[i]))
                    i += 1
            if depth > 0:
                malformed = True
            continue

        # -- line comment (2+ dashes not part of an operator)
        if src.startswith("--", i) and not (i > 0 and src[i - 1] in _SYMBOLS):
            j = i
            while j < n and src[j] == "-":
                j += 1
            if j >= n or src[j] not in _SYMBOLS:
                while i < n and src[i] != "\n":
                    code.append(" ")
                    i += 1
                continue

        # "string" literal (escapes and string gaps)
        if c == '"':
            code.append(" ")
            i += 1
            while i < n and src[i] != '"':
                if src[i] == "\n":
                    malformed = True
                if src[i] != "\\":
                    code.append(_blank(src[i]))
                    i += 1
                    continue
                if i + 1 < n and src[i + 1].isspace():
                    code.append(" ")
                    i += 1
                    while i < n and src[i].isspace():
                        code.append(_blank(src[i]))
                        i += 1
                    if i < n and src[i] == "\\":
                        code.append(" ")
                        i += 1
                    else:
                        malformed = True
                elif i + 1 < n and src[i + 1] == "^":
                    stop = min(i + 3, n)
                    code.extend(_blank(ch) for ch in src[i:stop])
                    i = stop
                else:
                    stop = min(i + 2, n)
                    code.extend(_blank(ch) for ch in src[i:stop])
                    i = stop
            if i < n:
                code.append(" ")
                i += 1
            else:
                malformed = True
            continue

        # 'c' char literal (not prime, not promoted 'Constructor)
        if c == "'" and not (i > 0 and _is_ident(src[i - 1])):
            end = -1
            if i + 1 < n and src[i + 1] == "\\":
                frm = i + 4 if (i + 2 < n and src[i + 2] == "^") else i + 3
                end = src.find("'", frm, min(i + 12, n))
            elif i + 2 < n and src[i + 2] == "'":
                end = i + 2
            if end != -1:
                code.extend(_blank(ch) for ch in src[i : end + 1])
                i = end + 1
                continue

        code.append(c)
        i += 1

    return Lexed("".join(code), pragmas, malformed)


def _pragma_parts(p: str) -> tuple[str, str]:
    m = re.match(r"([A-Za-z0-9_]*)", p)
    name = m.group(1) if m else ""
    return name.upper(), p[len(name) :].strip()


def _extensions(lexed: Lexed) -> list[str]:
    out: list[str] = []
    for p in lexed.pragmas:
        name, args = _pragma_parts(p)
        if name == "LANGUAGE":
            for item in args.split(","):
                e = item.strip()
                if e:
                    out.append(e)
    return out


def _cpp_lines(raw: str) -> list[str]:
    out: list[str] = []
    for ln in re.split(r"[\n\r]", raw):
        s = ln.lstrip()
        if s.startswith("#") and not s.startswith("#-}"):
            out.append(_norm(s))
    return out


def _imports(lexed: Lexed) -> list[tuple[str, str]]:
    code = lexed.code
    n = len(code)
    out: list[tuple[str, str]] = []
    i = 0
    while i + 6 <= n:
        if (
            code[i : i + 6] == "import"
            and (i == 0 or not (_is_ident(code[i - 1]) or code[i - 1] == "."))
            and (i + 6 >= n or not _is_ident(code[i + 6]))
        ):
            line_start = code.rfind("\n", 0, i)
            col = i - (line_start + 1) if line_start != -1 else i
            j = i
            while j < n and code[j] not in (";", "}"):
                if code[j] == "\n":
                    k = j + 1
                    ind = 0
                    while k < n:
                        if code[k] in (" ", "\t"):
                            ind += 1
                        elif code[k] == "\n":
                            ind = 0
                        else:
                            break
                        k += 1
                    if k >= n or ind <= col:
                        break
                j += 1
            decl = _norm(code[i:j])
            tokens = [t for t in re.split(r"[\s(]+", decl) if t]
            mod = ""
            for tok in tokens[1:]:
                if tok not in ("qualified", "safe"):
                    mod = tok
                    break
            out.append((mod, decl))
            i = max(j, i + 6)
        else:
            i += 1
    return out


def _has_prefix(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + ".")


def _counted(code: str) -> collections.Counter[str]:
    counts: collections.Counter[str] = collections.Counter()
    for m in re.finditer(r"[A-Za-z0-9_'#.]+", code):
        last = m.group(0).rsplit(".", 1)[-1]
        if "unsafe" in last.lower() or last in COUNTED:
            counts[last] += 1
    return counts


def _has_foreign(code: str) -> bool:
    words = [w for w in re.split(r"[^A-Za-z0-9_'#]+", code) if w]
    return any(
        words[i] == "foreign" and words[i + 1] in ("import", "export")
        for i in range(len(words) - 1)
    )


def check_file(
    base_src: str,
    cand_src: str,
    local_modules: set[str],
    base_imports: set[str],
    base_decls: set[str],
) -> list[str]:
    """Compare one candidate Haskell file against its baseline counterpart."""
    lb, lc = lex_haskell(base_src), lex_haskell(cand_src)
    errs: list[str] = []

    if lc.malformed:
        errs.append("unterminated or malformed string, comment or pragma")
    if "\t" in lc.code and "\t" not in lb.code:
        errs.append("tab character in Haskell code (ambiguous layout indentation)")
    if "\x0b" in cand_src or "\x0c" in cand_src or "\r" in cand_src.replace("\r\n", ""):
        errs.append("lone CR, vertical tab or form feed")

    # Pragmas
    base_exts = set(_extensions(lb))
    base_other = [
        p
        for p in lb.pragmas
        if _pragma_parts(p)[0] != "LANGUAGE" and _pragma_parts(p)[0] not in SAFE_PRAGMAS
    ]
    for p in lc.pragmas:
        name, _ = _pragma_parts(p)
        if name == "LANGUAGE" or name in SAFE_PRAGMAS:
            continue
        if p in base_other:
            base_other.remove(p)
        else:
            errs.append(f"pragma {{-# {p} #-}} is not in the baseline file")

    banned_lower = {e.lower() for e in BANNED_EXTENSIONS}
    base_only_lower = {e.lower() for e in BASELINE_ONLY_EXTENSIONS}
    for e in _extensions(lc):
        bare = e[2:] if e.startswith("No") else e
        if bare.lower() in banned_lower:
            errs.append(f"extension {e} is not allowed")
        elif bare.lower() in base_only_lower:
            if e not in base_exts:
                errs.append(f"extension {e} is only allowed where the baseline file has it")
        elif e not in SAFE_EXTENSIONS and e not in base_exts:
            errs.append(f"extension {e} is not on the safe list or in the baseline file")

    # CPP directives (raw source)
    base_cpp = _cpp_lines(base_src)
    for d in _cpp_lines(cand_src):
        if d in base_cpp:
            base_cpp.remove(d)
        else:
            errs.append(f"CPP directive {d!r} is not in the baseline file")

    # Imports
    same_file_decls = {decl for _, decl in _imports(lb)}
    for mod, decl in _imports(lc):
        if not mod or not ("A" <= mod[0] <= "Z"):
            errs.append(f"import not understood: {decl!r}")
        elif any(_has_prefix(mod, b) for b in BANNED_MODULES):
            if decl not in same_file_decls:
                errs.append(
                    f"import of {mod} is only allowed as an exact copy of this baseline file's: {decl!r}"
                )
        elif mod in local_modules or mod in SAFE_MODULES:
            continue
        elif (
            any(_has_prefix(mod, p) for p in SENSITIVE_PREFIXES)
            or mod.endswith(".Internal")
            or mod.endswith(".Unsafe")
            or ".Internal." in mod
        ):
            if decl not in base_decls:
                errs.append(f"import of {mod} must match a baseline import exactly: {decl!r}")
        elif mod not in base_imports:
            errs.append(
                f"import of {mod}: not imported by the baseline, not package-local, not on the safe list"
            )

    # Tokens
    if _has_foreign(lc.code):
        errs.append("foreign declaration")
    cb, cc = _counted(lb.code), _counted(lc.code)
    for k, n in sorted(cc.items()):
        was = cb.get(k, 0)
        if n > was:
            errs.append(f"{k}: {n} uses > baseline {was}")

    return errs


def _walk_files(root: pathlib.Path) -> dict[pathlib.Path, pathlib.Path]:
    out: dict[pathlib.Path, pathlib.Path] = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        if p.is_symlink() or p.is_file():
            rel = p.relative_to(root)
            out[rel] = p
    return out


def check_tree(base_dir: pathlib.Path, cand_dir: pathlib.Path, srcs: list[str]) -> list[str]:
    """Check an entire candidate tree against baseline_dir for the given src roots."""
    fb = _walk_files(base_dir)
    fc = _walk_files(cand_dir)
    errs: list[str] = []

    for rel, p in fc.items():
        if p.is_symlink():
            errs.append(f"{rel}: symlink not allowed")

    src_paths = [pathlib.Path(s) for s in srcs]

    def in_src(rel: pathlib.Path) -> pathlib.Path | None:
        for sp in src_paths:
            try:
                return rel.relative_to(sp)
            except ValueError:
                continue
        return None

    for rel in sorted(set(fb) ^ set(fc)):
        if rel in fc:
            errs.append(f"{rel}: added file (file set is frozen)")
        else:
            errs.append(f"{rel}: deleted file (file set is frozen)")

    local_modules: set[str] = set()
    base_imports: set[str] = set()
    base_decls: set[str] = set()
    for rel, p in fb.items():
        sub = in_src(rel)
        if sub is not None and rel.suffix == ".hs":
            local_modules.add(sub.with_suffix("").as_posix().replace("/", "."))
            lb = lex_haskell(p.read_text(encoding="utf-8", errors="replace"))
            for mod, decl in _imports(lb):
                base_imports.add(mod)
                base_decls.add(decl)

    for rel in sorted(set(fb) & set(fc)):
        if fc[rel].is_symlink():
            continue
        b_bytes = fb[rel].read_bytes()
        c_bytes = fc[rel].read_bytes()
        if b_bytes == c_bytes:
            continue
        if in_src(rel) is None:
            errs.append(f"{rel}: modified outside allowed src roots {srcs}")
            continue
        if rel.suffix != ".hs":
            errs.append(f"{rel}: non-Haskell file modified")
            continue
        file_errs = check_file(
            b_bytes.decode("utf-8", errors="replace"),
            c_bytes.decode("utf-8", errors="replace"),
            local_modules,
            base_imports,
            base_decls,
        )
        errs.extend(f"{rel}: {e}" for e in file_errs)

    return errs


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        print(
            "usage: policy_check.py BASELINE_DIR CANDIDATE_DIR SRC_ROOT [SRC_ROOT ...]",
            file=sys.stderr,
        )
        return 2
    base_dir = pathlib.Path(argv[1])
    cand_dir = pathlib.Path(argv[2])
    srcs = argv[3:]
    errs = check_tree(base_dir, cand_dir, srcs)
    if errs:
        print("policy failed:", file=sys.stderr)
        for e in errs[:20]:
            print(f"  - {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
