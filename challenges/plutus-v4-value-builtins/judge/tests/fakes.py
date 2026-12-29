"""Fake binaries for the judge: no GHC, no Valgrind, any POSIX machine.

`install` writes a reference, a candidate and a `valgrind` that runs its program
with UNDER_CALLGRIND=1 and reports a made-up count: 1000 to load the workload,
and 2000 (reference) or 1000 (candidate) to run it. A binary's behaviour is
named when it is installed; every other thing it does is what a good one does.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import tempfile
from unittest import mock

CHALLENGE = pathlib.Path(__file__).resolve().parents[2]

HARNESS = r"""#!/bin/sh
behaviour='@BEHAVIOUR@'
if [ -n "${UNDER_CALLGRIND:-}" ]; then
    case $behaviour in
    callgrind-fails) echo "no luck" >&2; exit 1 ;;
    callgrind-hangs) exec sleep 60 ;;
    esac
    exit 0
fi
# bench WORKLOAD REPS +RTS ... -t --machine-readable -RTS: 500 bytes to load the
# workload, and 3000 (reference) or 7000 (candidate) to run it.
case " $* " in *" +RTS "*" -t "*)
    case $3:$0 in 0:*) n=500 ;; */reference) n=3500 ;; *) n=7500 ;; esac
    case $behaviour in
    allocates-nothing) n=500 ;;
    allocates-without-a-figure) exit 0 ;;
    allocates-an-odd-figure) n=many ;;
    esac
    echo " [(\"bytes allocated\", \"$n\")" >&2
    echo ' ,("num_GCs", "0")]' >&2 ;;
esac
case $1:$behaviour in
bench:bench-fails | digest:digest-fails) echo "no luck" >&2; exit 1 ;;
bench:bench-hangs | digest:digest-hangs) exec sleep 60 ;;
bench:bench-prints-*) printf -- "${behaviour#bench-prints-}\\n" ;;
digest:wrong-digest) grep '^OP ' "$2" | sed 's/.*/ok 00/' ;;
digest:*) grep '^OP ' "$2" | sed 's/.*/ok aa/' ;;
nf:lazy) grep '^OP ' "$2" | sed 's/.*/nf 3 0/' ;;
nf:*) grep '^OP ' "$2" | sed 's/.*/nf 0 0/' ;;
bench:*) echo 0.25 ;;
esac
"""

VALGRIND = r"""#!/bin/sh
# valgrind --tool=callgrind --callgrind-out-file=FILE EXE bench WORKLOAD REPS
ir=1000
if [ "$6" != 0 ]; then
    case $3 in */reference) ir=3000 ;; *) ir=2000 ;; esac
    if grep -q "^behaviour='no-work'" "$3"; then ir=1000; fi
fi
if ! grep -q "^behaviour='callgrind-no-total'" "$3"; then echo "summary: $ir"; fi >"${2#*=}"
shift 2
UNDER_CALLGRIND=1 exec "$@"
"""


def load_judge():
    spec = importlib.util.spec_from_file_location("judge", CHALLENGE / "judge" / "judge.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextlib.contextmanager
def installed(judge, reference: str = "good", candidate: str = "good"):
    with tempfile.TemporaryDirectory() as td:
        d = pathlib.Path(td)
        texts = {"valgrind": VALGRIND}
        texts["reference"] = HARNESS.replace("@BEHAVIOUR@", reference)
        texts["candidate"] = HARNESS.replace("@BEHAVIOUR@", candidate)
        for name, text in texts.items():
            (d / name).write_text(text, encoding="utf-8")
            (d / name).chmod(0o755)
        path = {"PATH": f"{d}{os.pathsep}{os.environ['PATH']}", "CB_SEED": "11"}
        with (
            mock.patch.dict(os.environ, path),
            mock.patch.object(judge, "REF_BIN", d / "reference"),
            mock.patch.object(judge, "CAND_BIN", d / "candidate"),
        ):
            yield


@contextlib.contextmanager
def impatient(judge, role: str, program: str):
    """Waits 1 s for that role's runs by `program` ("valgrind", or the binary
    itself), not what the judge gives them. Yields the list of what it gave."""
    real_run = judge.subprocess.run
    given: list[float] = []

    def run(cmd, **options):
        by = "valgrind" if cmd[0] == "valgrind" else "binary"
        exe = cmd[3] if by == "valgrind" else cmd[0]
        if by == program and exe.endswith(f"/{role}"):
            given.append(options["timeout"])
            options["timeout"] = 1
        return real_run(cmd, **options)

    with mock.patch.object(judge.subprocess, "run", run):
        yield given


@contextlib.contextmanager
def recorded(judge):
    """Yields the list of the commands that the judge runs."""
    real_run = judge.subprocess.run
    seen: list[list[str]] = []

    def run(cmd, **options):
        seen.append(list(cmd))
        return real_run(cmd, **options)

    with mock.patch.object(judge.subprocess, "run", run):
        yield seen


def run_all(judge, command: str) -> tuple[int, dict, str]:
    """The exit code, the JSON and the stderr of `judge.py <command>`."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = judge.main(["judge.py", command])
    return code, json.loads(out.getvalue()), err.getvalue()


def run(judge, command: str) -> tuple[int, dict]:
    """The exit code and the JSON of `judge.py <command>`."""
    return run_all(judge, command)[:2]
