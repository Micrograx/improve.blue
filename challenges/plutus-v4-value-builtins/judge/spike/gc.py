#!/usr/bin/env python3
"""Temporary: how steady the instruction count is, and what the garbage collector
has to do with it, on a CI runner. judge/test.sh runs it there after the tests;
it is removed once its log has been read. It only reports: whatever it finds, it
exits 0.

The candidate is the unchanged baseline, so every score should be 1. A count is
Callgrind's Ir at 20 repetitions less that at 0, as in judge.py. Here the
Callgrind runs also take `+RTS -t --machine-readable`, so that each says how many
collections it made itself; that costs the same in both runs of a count.

  1. the default setting (-A4m), -A256m and -A64m: scores and collections
  2. what one major collection costs
  3. whether the length of a path or of the environment moves a collection
  4. the bytes that 20 repetitions allocate

They run in the order 4, 1 (-A4m), 2, 3, 1 (-A256m), 1 (-A64m), RUNS at a time.
At LIMIT seconds no new run starts, so -A64m is the first to lose seeds. Seeds
that are not complete are left out, and the log says how many are in.
"""
from __future__ import annotations

import concurrent.futures as cf
import os
import pathlib
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple

CHALLENGE = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CHALLENGE / "judge"))
import judge  # noqa: E402

CANDIDATE = CHALLENGE / "candidate"
LIMIT = float(os.environ.get("SPIKE_LIMIT", "330"))
SEEDS = [int(s) for s in os.environ.get("SPIKE_SEEDS", "").split()] or [*range(40), 106]
RUNS = int(os.environ.get("SPIKE_RUNS", "4"))
REPS = judge.CALLGRIND_REPS
FAR = 0.0005
START = time.monotonic()


class Run(NamedTuple):
    ir: int  # Callgrind's count, 0 for a native run
    major: int
    minor: int
    allocated: int


class Job(NamedTuple):
    exe: pathlib.Path
    workload: pathlib.Path
    reps: int
    rts: str = ""  # a further RTS option
    native: bool = False
    pad: int = 0  # bytes of a variable added to the environment


def left() -> float:
    return LIMIT - (time.monotonic() - START)


def say(*words: object) -> None:
    print(f"gc.py: {time.monotonic() - START:4.0f}s", *words, flush=True)


def one(job: Job) -> Run | None:
    """None: it did not run, because the time is over, or it failed."""
    if left() <= 0:
        return None
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": os.environ["HOME"]}
    if job.pad:
        env["SPIKE_PAD"] = "x" * job.pad
    command = [str(job.exe), "bench", str(job.workload), str(job.reps), "+RTS"]
    command += [*job.rts.split(), "-t", "--machine-readable", "-RTS"]
    with tempfile.TemporaryDirectory(prefix="pv4-cg-") as td:
        out = pathlib.Path(td) / "out.cg"
        if not job.native:
            command = ["valgrind", "--tool=callgrind", f"--callgrind-out-file={out}", *command]
        try:
            proc = subprocess.run(
                command, env=env, capture_output=True, text=True, errors="replace", timeout=90, check=True
            )
            stats = dict(re.findall(r'\("([^"]+)", "([^"]*)"\)', proc.stderr))
            total = None if job.native else re.search(rb"^(?:summary|totals):\s+(\d+)", out.read_bytes(), re.M)
            major = int(stats["major_gcs"])
            return Run(
                int(total.group(1)) if total else 0, major, int(stats["num_GCs"]) - major, int(stats["bytes allocated"])
            )
        except (OSError, subprocess.SubprocessError, KeyError, ValueError) as exc:
            say(f"a run failed: {exc!r} {str(getattr(exc, 'stderr', '') or '')[-300:]}")
            return None


def runs(jobs: list[Job]) -> list[Run | None]:
    with cf.ThreadPoolExecutor(RUNS) as pool:
        return list(pool.map(one, jobs))


def minus(work: Run | None, load: Run | None) -> Run | None:
    return Run(*(w - x for w, x in zip(work, load, strict=True))) if work and load else None


def works(jobs: list[Job]) -> list[Run | None]:
    """What each job's repetitions add to the same run with none."""
    both = runs([j._replace(reps=reps) for j in jobs for reps in (0, j.reps)])
    return [minus(both[i + 1], both[i]) for i in range(0, len(both), 2)]


def spread(xs: list[float] | list[int], form: str = ",") -> str:
    return f"lowest {min(xs):{form}}, median {statistics.median(xs):{form}}, highest {max(xs):{form}}"


def machine() -> None:
    info = pathlib.Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
    model = re.search(r"^model name\s*:\s*(.*)$", info, re.M)
    load = " ".join(f"{x:.2f}" for x in os.getloadavg())
    say(f"cpu {model.group(1) if model else 'unnamed'!r}, {os.cpu_count()} cores, {os.uname().machine}, load {load}")


def build() -> None:
    shutil.rmtree(CANDIDATE, ignore_errors=True)
    shutil.copytree(CHALLENGE / "baseline", CANDIDATE)
    proc = subprocess.run(["./build.sh"], cwd=CHALLENGE, capture_output=True, text=True, errors="replace", timeout=240)
    say(f"build.sh on the baseline: exit {proc.returncode} {proc.stderr[-300:] if proc.returncode else ''}")
    proc.check_returncode()


def allocation(files: dict[int, pathlib.Path]) -> dict[int, Run]:
    """Part 4, and which seeds have a major collection in the counted part."""
    found = works([Job(judge.REF_BIN, files[s], REPS, native=True) for s in SEEDS])
    native = {s: r for s, r in zip(SEEDS, found, strict=True) if r}
    bytes_ = {r.allocated: s for s, r in native.items()}
    low, high = min(bytes_), max(bytes_)
    say(
        f"4. {REPS} repetitions allocate {spread(list(bytes_))} bytes (seeds {bytes_[low]} and {bytes_[high]},"
        f" {len(native)} seeds); three times the highest is {3 * high / 2**20:.0f} MiB"
    )
    return native


def setting(name: str, rts: str, files: dict[int, pathlib.Path]) -> None:
    """Part 1 for one RTS setting."""
    sides = (judge.REF_BIN, judge.CAND_BIN)
    natives = works([Job(exe, files[s], REPS, rts, native=True) for s in SEEDS for exe in sides])
    counts = works([Job(exe, files[s], REPS, rts) for s in SEEDS for exe in sides])
    rows = []
    for i, s in enumerate(SEEDS):
        quad = (*counts[2 * i : 2 * i + 2], *natives[2 * i : 2 * i + 2])
        if all(quad):
            rows.append((s, *quad))
    if not rows:
        say(f"1. {name}: no complete seed")
        return
    scores = {s: ref.ir / cand.ir for s, ref, cand, _, _ in rows}
    say(f"1. {name}: {len(rows)} of {len(SEEDS)} seeds, score {spread(list(scores.values()), '.6f')}")
    say(f"1. {name}: reference's count {spread([r[1].ir for r in rows])}")
    for where, a, b in (("under Callgrind", 1, 2), ("natively", 3, 4)):
        tally: dict[str, int] = {}
        for row in rows:
            key = f"ref {row[a].major}+{row[a].minor} cand {row[b].major}+{row[b].minor}"
            tally[key] = tally.get(key, 0) + 1
        say(f"1. {name}: major+minor collections in the counted part, {where}: {tally}")
    some = [r[0] for r in rows if any(x.major for x in r[1:])]
    say(f"1. {name}: seeds with a major collection there, in any of the runs: {some}")
    far = [r for r in rows if abs(scores[r[0]] - 1) > FAR]
    say(f"1. {name}: {len(far)} seeds further than {FAR} from 1")
    for s, ref, cand, nref, ncand in far:
        say(
            f"1. {name}: seed {s} score {scores[s]:.6f} ref {ref.ir:,} cand {cand.ir:,}; major+minor under Callgrind"
            f" ref {ref.major}+{ref.minor} cand {cand.major}+{cand.minor},"
            f" natively ref {nref.major}+{nref.minor} cand {ncand.major}+{ncand.minor}"
        )


def cost(seeds: list[int], files: dict[int, pathlib.Path]) -> None:
    """Part 2: the count of every single repetition, by the collections it made."""
    points = range(0, 25)
    for s in seeds:
        done = runs([Job(judge.REF_BIN, files[s], r) for r in points])
        kinds: dict[str, list[int]] = {"none": [], "minor": [], "major": []}
        steps = []
        for r in points[1:]:
            step = minus(done[r], done[r - 1])
            if step:
                kinds["major" if step.major else "minor" if step.minor else "none"].append(step.ir)
                steps.append(f"{step.ir:,}" + "*" * (step.major > 0) + "'" * (step.minor > 0))
        say(f"2. seed {s}: Ir of repetitions 1 to {points[-1]} (' minor, * major collection): {' '.join(steps)}")
        mean = {k: statistics.mean(v) for k, v in kinds.items() if v}
        say(f"2. seed {s}: mean Ir " + ", ".join(f"with {k} {m:,.0f} ({len(kinds[k])})" for k, m in mean.items()))
        if "none" in mean:
            for k in ("minor", "major"):
                if k in mean:
                    say(f"2. seed {s}: one {k} collection costs about {mean[k] - mean['none']:,.0f}")


def shifts(seeds: list[int], files: dict[int, pathlib.Path], root: pathlib.Path) -> None:
    """Part 3."""
    for s in seeds:
        jobs, names = [], []
        for extra in (0, 5, 40, 200):
            folder = root / ("p" * (extra + 1))
            folder.mkdir(exist_ok=True)
            path = folder / f"{s:03}.wl"
            shutil.copyfile(files[s], path)
            jobs.append(Job(judge.REF_BIN, path, REPS))
            names.append(f"path+{extra}")
        for pad in (50, 1000, 8000):
            jobs.append(Job(judge.REF_BIN, files[s], REPS, pad=pad))
            names.append(f"env+{pad}")
        found = [(n, r) for n, r in zip(names, works(jobs), strict=True) if r]
        say(f"3. seed {s}: " + "; ".join(f"{n} {r.ir:,} ({r.major}+{r.minor})" for n, r in found))


def main() -> None:
    machine()
    build()
    with tempfile.TemporaryDirectory(prefix="pv4-score-") as td:
        root = pathlib.Path(td)
        files = {}
        for s in sorted({*SEEDS, 1, 2, 12, 35, 106}):
            files[s] = root / f"{s:03}.wl"
            judge.write_workload_file(judge.generate_workload(s, include_adversarial=False), files[s])
        native = allocation(files)
        # The seeds were found on aarch64: the runner may have others.
        have = [s for s, r in native.items() if r.major]
        have_not = [s for s, r in native.items() if not r.major]
        say(f"4. seeds with a major collection in the counted part, natively: {have}")
        setting("-A4m (default)", "", files)
        cost([12, 35, 106] + [s for s in have if s not in (12, 35, 106)][:1], files)
        shifts([12, *(s for s in have_not if s != 12)][:3], files, root)
        setting("-A256m", "-A256m", files)
        setting("-A64m", "-A64m", files)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # reports, and never fails the job
        say(f"stopped: {exc!r}")
    finally:
        shutil.rmtree(CANDIDATE, ignore_errors=True)
        say("done")
