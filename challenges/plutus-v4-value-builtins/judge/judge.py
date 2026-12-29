#!/usr/bin/env python3
"""Judge for plutus-v4-value-builtins (verify and score).

Runs the reference (.bin/reference) and the candidate (.bin/candidate) on a
workload generated from CB_SEED: verify compares their digests and what each
result leaves unevaluated; score counts instructions with Valgrind's Callgrind
and guards that with paired wall-time blocks. The source policy is cb's.

Exit codes:
  0 = verify passed / score JSON emitted
  1 = candidate refused
  2 = infrastructure error (missing CB_SEED, missing binary/valgrind, ref error)

From Cerkoryn's scaffold for this challenge, Apache-2.0 (NOTICE).
"""
from __future__ import annotations

import functools
import json
import math
import os
import pathlib
import random
import re
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
from collections.abc import Callable
from typing import Any, NamedTuple

CHALLENGE_DIR = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = CHALLENGE_DIR / ".bin"
REF_BIN = BIN_DIR / "reference"
CAND_BIN = BIN_DIR / "candidate"

# Pinned constants matching PlutusCore.Value and PlutusCore.Arrays @ 3aa9fa5
MAX_KEY_LEN = 32
MIN_QTY = -(1 << 127)
MAX_QTY = (1 << 127) - 1
POLICY_FILTER_MAX_IDS = 256
VALUE_DATA_MAX_SIZE = 40_000
MAX_INDEX_COUNT = 1024

WALL_REPS = int(os.environ.get("CB_WALL_REPS", "600"))
CALLGRIND_REPS = int(os.environ.get("CB_CALLGRIND_REPS", "20"))
WALL_ATTEMPTS = 3
# The counted runs' allocation area, not the timed ones'. With GHC's own 4 MB a
# major garbage collection falls in the counted part on some seeds, by chance,
# and is worth many times the bar. The counted part starts after a collection
# and has none while it allocates less than this (the reference: about 85 MB,
# most of it for the Values that the operations take).
COUNT_AREA = "-A256m"
# The largest file that a program may write; one that goes on is killed. What it
# writes to stderr goes to a file. A Callgrind report is under 1 MB.
MAX_FILE_BYTES = 64 << 20
# Seconds for one run of a binary.
VERIFY_TIMEOUT = 120
CALLGRIND_TIMEOUT = 300
WALL_TIMEOUT = 15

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


class InfraError(RuntimeError):
    """The reference, the judge or the machine is at fault (maps to exit code 2)."""


class Refusal(RuntimeError):
    """The candidate is at fault (maps to exit code 1)."""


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
    lines: list[str] = ["# Generated by judge/judge.py"]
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
# Subprocess runners (real Haskell binaries + Callgrind)
# ---------------------------------------------------------------------------

def _fault(is_ref: bool) -> type[RuntimeError]:
    """What to raise when a binary misbehaves."""
    return InfraError if is_ref else Refusal


def _run(cmd: list[str], exe: pathlib.Path, timeout: int, is_ref: bool) -> str:
    """The stdout of `cmd`, which runs `exe` (itself, or under valgrind) and has
    succeeded. Its stderr is for people: a candidate can write there, so nothing
    is decided by it, and only its end is read."""
    what = exe.name if cmd[0] == str(exe) else f"{exe.name} under {cmd[0]}"
    with tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=err, text=True, errors="replace", timeout=timeout
            )
        except subprocess.TimeoutExpired:
            raise _fault(is_ref)(f"{what}: over {timeout} s") from None
        if proc.returncode != 0:
            err.seek(max(0, err.seek(0, os.SEEK_END) - 300))
            end = err.read().decode(errors="replace")
            raise _fault(is_ref)(f"{what} exited {proc.returncode}: {end}")
    return proc.stdout


def _run_bin_lines(exe: pathlib.Path, subcmd: str, wl_path: pathlib.Path, *, is_ref: bool = False) -> list[str]:
    return _run([str(exe), subcmd, str(wl_path)], exe, VERIFY_TIMEOUT, is_ref).splitlines()


def _parse_nf(line: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"nf (\d+) (\d+)", line)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _callgrind_ir(
    exe: pathlib.Path, wl_path: pathlib.Path, mode: str, reps: int, filt: str = "all", *, is_ref: bool = False
) -> int:
    """The instructions of a whole run of the harness in `mode`: "bench" or "build"."""
    with tempfile.NamedTemporaryFile(suffix=".cg") as report:
        cmd = ["valgrind", "--tool=callgrind", f"--callgrind-out-file={report.name}"]
        cmd += [str(exe), mode, str(wl_path), str(reps)]
        if filt != "all":
            cmd.append(filt)
        cmd += ["+RTS", COUNT_AREA, "-RTS"]
        _run(cmd, exe, CALLGRIND_TIMEOUT, is_ref)
        m = re.search(rb"^(?:summary|totals):\s+(\d+)", pathlib.Path(report.name).read_bytes(), re.M)
    if not m:
        raise _fault(is_ref)(f"callgrind reported no total for {exe.name}")
    return int(m.group(1))


def _rts_figure(
    exe: pathlib.Path, wl_path: pathlib.Path, mode: str, reps: int, name: str, *, is_ref: bool = False
) -> int:
    """One figure of GHC's own statistics for a run with the counted runs' setting.
    GHC writes them to a file of the judge's, which no code of a candidate knows."""
    with tempfile.NamedTemporaryFile(suffix=".rts") as stats:
        rts = ["+RTS", COUNT_AREA, f"-t{stats.name}", "--machine-readable", "-RTS"]
        _run([str(exe), mode, str(wl_path), str(reps), *rts], exe, WALL_TIMEOUT, is_ref)
        text = pathlib.Path(stats.name).read_text(encoding="utf-8", errors="replace")
    m = re.search(rf'\("{re.escape(name)}", "(\d+)"\)', text)
    if not m:
        raise _fault(is_ref)(f"{exe.name} reported no {name!r}, for what it allocates: {text[-100:]!r}")
    return int(m.group(1))


class Cost(NamedTuple):
    """What the operations cost both programs, and what `build` runs cost, whole."""

    reference: int
    candidate: int
    reference_build: int
    candidate_build: int


def _cost(measure: Callable[..., int]) -> Cost:
    """`measure(exe, mode, reps, is_ref=)` for the operations alone.

    In every repetition the harness makes the Values that an operation takes, and
    then runs it (`bench`); `build` only makes them. Making them costs several
    times what the operations do, and `pack`, which makes them, is no builtin. So
    the reference's `build` run is taken off its `bench` run, and off the
    candidate's, whose own dearer way to make them is thus counted in full. A
    cheaper one is worth nothing by itself: then its own `build` run is taken off.
    """
    runs = {}
    for exe, is_ref in ((REF_BIN, True), (CAND_BIN, False)):
        for mode in ("build", "bench"):
            runs[mode, is_ref] = measure(exe, mode, CALLGRIND_REPS, is_ref=is_ref)
    build_ref, build_cand = runs["build", True], runs["build", False]
    return Cost(
        reference=runs["bench", True] - build_ref,
        candidate=runs["bench", False] - min(build_ref, build_cand),
        reference_build=build_ref,
        candidate_build=build_cand,
    )


def _wall_seconds(
    exe: pathlib.Path, wl_path: pathlib.Path, reps: int, *, is_ref: bool = False
) -> tuple[float, float]:
    """The seconds of the operations, and of making their Values."""
    out = _run([str(exe), "time", str(wl_path), str(reps)], exe, WALL_TIMEOUT, is_ref)
    try:
        ops, build = map(float, out.split())
    except ValueError:
        ops = build = math.nan
    if not (0 < ops < math.inf and 0 < build < math.inf):
        raise _fault(is_ref)(f"{exe.name} printed no times: {out[-100:]!r}")
    return ops, build


# ---------------------------------------------------------------------------
# Statistical paired BCCB/CBBC wall-time guard (exact provably.fast v3 math)
# ---------------------------------------------------------------------------

def rel_mad(xs: list[float]) -> float:
    m = statistics.median(xs)
    if m <= 0:
        return float("inf")
    return statistics.median(abs(x - m) for x in xs) / m


def run_paired_wall_guard(
    measure_once: Callable[[bool], tuple[float, float]],
    blocks: int,
    max_dispersion: float,
    max_attempts: int = WALL_ATTEMPTS,
) -> dict[str, Any]:
    """Run mirrored BCCB/CBBC paired wall-time blocks.

    `measure_once(is_candidate)` gives the seconds of the operations and those of
    making their Values. A block's ratio is the candidate's worse one: of the
    operations alone, or with the making. The spreads are the operations'.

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
            b_blk: list[tuple[float, float]] = []
            c_blk: list[tuple[float, float]] = []
            for is_cand in order:
                (c_blk if is_cand else b_blk).append(measure_once(is_cand))
            b_ops, c_ops = ([ops for ops, _ in blk] for blk in (b_blk, c_blk))
            b_sum, c_sum = ([ops + build for ops, build in blk] for blk in (b_blk, c_blk))
            ratios.append(
                max(
                    statistics.median(c_ops) / statistics.median(b_ops),
                    statistics.median(c_sum) / statistics.median(b_sum),
                )
            )
            all_b.extend(b_ops)
            all_c.extend(c_ops)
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

def verify(seed: int) -> dict[str, Any]:
    wl = generate_workload(seed, include_adversarial=True)

    if not (REF_BIN.is_file() and os.access(REF_BIN, os.X_OK)):
        raise InfraError(f"missing reference binary at {REF_BIN} (run ./setup.sh)")
    if not (CAND_BIN.is_file() and os.access(CAND_BIN, os.X_OK)):
        raise InfraError(f"missing candidate binary at {CAND_BIN} (run ./build.sh)")
    with tempfile.TemporaryDirectory(prefix="pv4-verify-") as td:
        wl_path = pathlib.Path(td) / "verify.wl"
        write_workload_file(wl, wl_path)
        ref_dig = _run_bin_lines(REF_BIN, "digest", wl_path, is_ref=True)
        cand_dig = _run_bin_lines(CAND_BIN, "digest", wl_path, is_ref=False)
        return _compare_verify_outputs(wl, ref_dig, cand_dig, wl_path)


def _compare_verify_outputs(
    wl: dict[str, Any],
    ref_dig: list[str],
    cand_dig: list[str],
    wl_path: pathlib.Path,
) -> dict[str, Any]:
    # The harness goes through the operations once for each way to make their Values.
    ops = [(f"{kind}{how}", args) for how in ("", " on Values by insertCoin") for kind, args in wl["ops"]]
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
            f"all {len(wl['ops'])} ops matched in both passes ({len(ok_indices)} ok + {n_err} expected "
            f"rejections), invariants and HeapWalk clean"
        ),
    }


def score(seed: int) -> dict[str, Any]:
    blocks = int(os.environ.get("CB_PERF_BLOCKS", "4"))
    max_disp = float(os.environ.get("CB_PERF_MAX_DISPERSION", "0.08"))
    wl = generate_workload(seed, include_adversarial=False)

    if not shutil.which("valgrind"):
        raise InfraError("valgrind not found on PATH (required for Callgrind scoring)")
    if not (REF_BIN.is_file() and os.access(REF_BIN, os.X_OK)):
        raise InfraError(f"missing reference binary at {REF_BIN} (run ./setup.sh)")
    if not (CAND_BIN.is_file() and os.access(CAND_BIN, os.X_OK)):
        raise InfraError(f"missing candidate binary at {CAND_BIN} (run ./build.sh)")

    with tempfile.TemporaryDirectory(prefix="pv4-score-") as td:
        wl_path = pathlib.Path(td) / "score.wl"
        write_workload_file(wl, wl_path)

        def instructions(exe: pathlib.Path, mode: str, reps: int, *, is_ref: bool, filt: str = "all") -> int:
            return _callgrind_ir(exe, wl_path, mode, reps, filt, is_ref=is_ref)

        def allocation(exe: pathlib.Path, mode: str, reps: int, *, is_ref: bool) -> int:
            return _rts_figure(exe, wl_path, mode, reps, "bytes allocated", is_ref=is_ref)

        ir, allocated = _cost(instructions), _cost(allocation)
        for what, cost in (("instructions", ir), ("bytes allocated", allocated)):
            for role, spent, is_ref in (("reference", cost.reference, True), ("candidate", cost.candidate, False)):
                if spent <= 0:
                    raise _fault(is_ref)(f"the operations cost the {role} no {what}: {spent}")

        per_builtin: dict[str, dict[str, Any]] = {}
        if os.environ.get("CB_PER_BUILTIN") == "1":
            for b in BUILTINS_ALL:
                one = _cost(functools.partial(instructions, filt=b))
                if one.reference > 0 and one.candidate > 0:
                    per_builtin[b] = {
                        "reference_ir": one.reference,
                        "candidate_ir": one.candidate,
                        "speedup": round(one.reference / one.candidate, 4),
                    }

        wall_info = run_paired_wall_guard(
            lambda is_cand: _wall_seconds(
                CAND_BIN if is_cand else REF_BIN, wl_path, WALL_REPS, is_ref=not is_cand
            ),
            blocks=blocks,
            max_dispersion=max_disp,
        )

    return {
        "metrics": {
            "speedup": round(ir.reference / ir.candidate, 6),
            "instructions": ir.candidate,
            "reference_instructions": ir.reference,
            "build_instructions": ir.candidate_build,
            "reference_build_instructions": ir.reference_build,
            "allocated": allocated.candidate,
            "reference_allocated": allocated.reference,
            **wall_info,
            "n_ops": len(wl["ops"]),
            "per_builtin": per_builtin,
        }
    }


def _failed(cmd: str, detail: str, *, infra: bool) -> int:
    """Prints the JSON that cb reads and returns the exit code."""
    out: dict[str, Any] = {"ok": False, "detail": detail} if cmd == "verify" else {"error": detail}
    if infra:
        out["infra"] = True
        # cb's reason for a score without a verdict is stderr's last lines.
        print("judge.py:", " ".join(detail.split()), file=sys.stderr)
    print(json.dumps(out))
    return 2 if infra else 1


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("verify", "score"):
        return _failed("verify", "usage: judge.py (verify|score)", infra=True)
    cmd = argv[1]
    seed_str = os.environ.get("CB_SEED")
    if seed_str is None:
        return _failed(cmd, "CB_SEED environment variable is required", infra=True)
    try:
        seed = int(seed_str)
    except ValueError:
        return _failed(cmd, f"invalid CB_SEED: {seed_str!r}", infra=True)

    _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)  # the programs inherit the limit
    limit = MAX_FILE_BYTES if hard == resource.RLIM_INFINITY else min(MAX_FILE_BYTES, hard)
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))
    try:
        res = verify(seed) if cmd == "verify" else score(seed)
    except Refusal as exc:
        return _failed(cmd, str(exc)[-400:], infra=False)
    except Exception as exc:  # InfraError, and whatever else goes wrong in the judge
        return _failed(cmd, f"infra: {exc or repr(exc)}"[-400:], infra=True)
    print(json.dumps(res))
    return 0 if cmd == "score" or res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
