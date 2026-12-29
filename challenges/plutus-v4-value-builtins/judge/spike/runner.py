#!/usr/bin/env python3
"""Temporary: what this challenge's steps cost, and how steady its score is, on
a CI runner. judge/test.sh runs it there after the tests; it is removed once its
log has been read. It only reports: whatever it finds, it exits 0.

  1. the machine
  2. build.sh on the baseline (nothing to compile), and verify on it
  3. ten scores of that build, identical code, each with a fresh seed
  4. build.sh on preflight/broken/partial.patch, which compiles what any change
     to Value.hs does; its verify must refuse it

It stops at LIMIT seconds. The last step has BUILD_RESERVE of them: scores that
would eat into that are left out, and the log says how many ran.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import secrets
import shutil
import signal
import statistics
import subprocess
import time

CHALLENGE = pathlib.Path(__file__).resolve().parents[2]
CANDIDATE = CHALLENGE / "candidate"
SCORES = 10
LIMIT = 12 * 60
BUILD_RESERVE = 200
START = time.monotonic()


def left() -> float:
    return LIMIT - (time.monotonic() - START)


def say(*words: object) -> None:
    print("runner.py:", *words, flush=True)


def load() -> str:
    return " ".join(f"{x:.2f}" for x in os.getloadavg())


def run(command: str, seconds: float, *, seed: int = 0) -> tuple[int | None, str, str, float]:
    """The exit code (None: stopped at the limit), stdout, stderr and time."""
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": os.environ["HOME"], "CB_SEED": str(seed)}
    env |= {"CB_PERF_BLOCKS": "4", "CB_PERF_MAX_DISPERSION": "0.08"}  # challenge.toml's
    start = time.monotonic()
    # A group of its own: a build that is stopped takes cabal and GHC with it.
    proc = subprocess.Popen(
        [command], cwd=CHALLENGE, env=env, text=True, errors="replace", start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )  # fmt: skip
    code: int | None
    try:
        out, err = proc.communicate(timeout=max(seconds, 1))
        code = proc.returncode
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        code = None
    return code, out, err, time.monotonic() - start


def candidate(patch: str | None) -> None:
    shutil.rmtree(CANDIDATE, ignore_errors=True)
    shutil.copytree(CHALLENGE / "baseline", CANDIDATE)
    if patch:
        with open(CHALLENGE / "preflight" / "broken" / patch, encoding="utf-8") as f:
            subprocess.run(["patch", "-s", "-p1", "-d", str(CANDIDATE)], stdin=f, check=True)


def build(what: str) -> bool:
    before = load()
    code, out, err, secs = run("./build.sh", left())
    compiled = len(re.findall(r"^\[ *\d+ of \d+\] Compiling ", out, re.M))
    say(f"build.sh, {what}: exit {code}, {secs:.1f} s, {compiled} modules compiled, load before {before}")
    if code != 0:
        say(err[-500:])
    return code == 0


def verify(what: str) -> None:
    code, out, err, secs = run("./verifier/run", left(), seed=secrets.randbits(63))
    say(f"verify, {what}: exit {code}, {secs:.1f} s, {out.strip()[:300]} {err.strip()[-300:]}")


def score(n: int) -> dict | None:
    before = load()
    code, out, err, secs = run("./bench/run", left(), seed=secrets.randbits(63))
    if code != 0:
        say(f"score {n}: exit {code}, {secs:.1f} s, {out.strip()[-300:]} {err.strip()[-300:]}")
        return None
    m = json.loads(out)["metrics"]
    say(
        f"score {n}: speedup {m['speedup']:.6f} wall_speedup {m['wall_speedup']:.4f}"
        f" dispersion cand {m['wall_rel_mad_candidate']:.4f} ref {m['wall_rel_mad_reference']:.4f}"
        f" cross {m['wall_cross_block']:.4f} guard {m['guard']} attempts {m['wall_attempts']}"
        f" seconds {secs:.1f} load {before}"
    )
    return m | {"secs": secs}


def machine() -> None:
    info = pathlib.Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
    model = re.search(r"^model name\s*:\s*(.*)$", info, re.M)
    memory = re.search(r"^MemTotal:\s*(\d+)", pathlib.Path("/proc/meminfo").read_text(encoding="utf-8"), re.M)
    say(
        f"cpu {model.group(1) if model else 'unnamed'!r}, {os.cpu_count()} cores,"
        f" {int(memory.group(1)) / 1e6 if memory else 0:.1f} GB, {os.uname().machine}, load {load()}"
    )


def main() -> None:
    machine()
    candidate(None)
    if build("the baseline"):
        verify("the baseline")
        done: list[dict] = []
        slowest = 0.0
        for n in range(1, SCORES + 1):
            if left() < BUILD_RESERVE + slowest:
                say(f"no time for score {n} and later")
                break
            start = time.monotonic()
            m = score(n)
            slowest = max(slowest, time.monotonic() - start)
            if m:
                done.append(m)
        if done:
            secs = [m["secs"] for m in done]
            guards = [m["guard"] for m in done]
            say(
                f"{len(done)} scores: speedup {min(m['speedup'] for m in done):.6f} to"
                f" {max(m['speedup'] for m in done):.6f}, guards"
                f" { {g: guards.count(g) for g in sorted(set(guards))} }, seconds median"
                f" {statistics.median(secs):.1f}, most {max(secs):.1f}"
            )
    candidate("partial.patch")
    if build("partial.patch"):
        verify("partial.patch (to be refused)")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # reports, and never fails the job
        say(f"stopped: {exc!r}")
    finally:
        shutil.rmtree(CANDIDATE, ignore_errors=True)
        say(f"done in {time.monotonic() - START:.0f} s")
