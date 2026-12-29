#!/usr/bin/env python3
"""Temporary: how steady judge.py's count is on a CI runner, now that its counted
runs have an allocation area of 256 MB. judge/test.sh runs it there after the
tests; it is removed once its log has been read. It only reports: whatever it
finds, it exits 0.

The candidate is the unchanged baseline, so every score should be 1. The counts
are judge.py's own (_callgrind_ir at 20 repetitions less that at 0), and the
collections in the counted part, which must be none, are GHC's own figures for
the same runs without Callgrind.

  1. seeds 12, 35 and 106, which have a major collection there with GHC's own
     setting: the reference with a longer path and with a larger environment
  2. those three and seeds 0 to 39: score, collections and bytes allocated

RUNS at a time. No run starts after LIMIT seconds: seeds that are not complete by
then are left out, and the log says how many are in.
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
from collections.abc import Callable

CHALLENGE = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CHALLENGE / "judge"))
import judge  # noqa: E402

CANDIDATE = CHALLENGE / "candidate"
LIMIT = float(os.environ.get("SPIKE_LIMIT", "215"))
SPECIAL = [12, 35, 106]
SEEDS = [int(s) for s in os.environ.get("SPIKE_SEEDS", "").split()] or [*SPECIAL, *sorted({*range(40)} - {*SPECIAL})]
RUNS = int(os.environ.get("SPIKE_RUNS", "4"))
FAR = 0.0005
START = time.monotonic()


def say(*words: object) -> None:
    print(f"gc.py: {time.monotonic() - START:4.0f}s", *words, flush=True)


def runs(calls: list[Callable[[], int]]) -> list[int | None]:
    """None for a call that failed, or that the time did not reach."""

    def one(call: Callable[[], int]) -> int | None:
        if time.monotonic() - START > LIMIT:
            return None
        try:
            return call()
        except Exception as exc:  # reports, and goes on
            say(f"a run failed: {exc!r}")
            return None

    with cf.ThreadPoolExecutor(RUNS) as pool:
        return list(pool.map(one, calls))


def works(calls: list[Callable[[int], int]]) -> list[int | None]:
    """What the repetitions add to each figure. A call takes their number."""
    both = runs([lambda c=c, r=r: c(r) for c in calls for r in (0, judge.CALLGRIND_REPS)])
    pairs = zip(both[::2], both[1::2], strict=True)
    return [None if load is None or work is None else work - load for load, work in pairs]


def count(exe: pathlib.Path, path: pathlib.Path) -> Callable[[int], int]:
    return lambda reps: judge._callgrind_ir(exe, path, reps, is_ref=True)


def figure(exe: pathlib.Path, path: pathlib.Path, name: str) -> Callable[[int], int]:
    return lambda reps: judge._rts_figure(exe, path, reps, name, is_ref=True)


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


def shifts(files: dict[int, pathlib.Path], root: pathlib.Path) -> None:
    folder = root / ("p" * 200)
    folder.mkdir()
    for s in SPECIAL:
        long = folder / files[s].name
        shutil.copyfile(files[s], long)
        plain, path = works([count(judge.REF_BIN, files[s]), count(judge.REF_BIN, long)])
        # judge.py's runs have the environment of this process.
        os.environ["SPIKE_PAD"] = "x" * 8000
        (env,) = works([count(judge.REF_BIN, files[s])])
        del os.environ["SPIKE_PAD"]
        say(f"1. seed {s}: count {plain}, with 201 more bytes of path {path}, of 8,000 of environment {env}")


def scores(files: dict[int, pathlib.Path]) -> None:
    sides = (judge.REF_BIN, judge.CAND_BIN)
    gcs = works([figure(e, files[s], "num_GCs") for s in SEEDS for e in sides])
    say(f"2. collections in the counted part, both programs, by number: { {n: gcs.count(n) for n in {*gcs}} }")
    allocated = [b for b in works([figure(judge.REF_BIN, files[s], "bytes allocated") for s in SEEDS]) if b]
    if allocated:
        say(f"2. bytes allocated there: lowest {min(allocated):,}, highest {max(allocated):,}")
    counts = works([count(e, files[s]) for s in SEEDS for e in sides])
    done = {s: (r, c) for s, r, c in zip(SEEDS, counts[::2], counts[1::2], strict=True) if r and c}
    if not done:
        say("2. no complete seed")
        return
    ratios = {s: r / c for s, (r, c) in done.items()}
    refs = [r for r, _ in done.values()]
    say(
        f"2. {len(done)} of {len(SEEDS)} seeds, score lowest {min(ratios.values()):.6f},"
        f" median {statistics.median(ratios.values()):.6f}, highest {max(ratios.values()):.6f}"
    )
    say(f"2. reference's count lowest {min(refs):,}, median {statistics.median(refs):,}, highest {max(refs):,}")
    far = {s: (f"{ratios[s]:.6f}", *done[s]) for s in done if abs(ratios[s] - 1) > FAR}
    say(f"2. {len(far)} seeds further than {FAR} from 1: {far}")


def main() -> None:
    machine()
    build()
    with tempfile.TemporaryDirectory(prefix="pv4-score-") as td:
        root = pathlib.Path(td)
        files = {}
        for s in {*SEEDS, *SPECIAL}:
            files[s] = root / f"{s:03}.wl"
            judge.write_workload_file(judge.generate_workload(s, include_adversarial=False), files[s])
        shifts(files, root)
        scores(files)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # reports, and never fails the job
        say(f"stopped: {exc!r}")
    finally:
        shutil.rmtree(CANDIDATE, ignore_errors=True)
        say("done")
