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
behaviour=@BEHAVIOUR@
if [ -n "${UNDER_CALLGRIND:-}" ]; then
    case $behaviour in
    callgrind-fails) echo "no luck" >&2; exit 1 ;;
    callgrind-hangs) exec sleep 60 ;;
    esac
fi
case $1:$behaviour in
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
fi
echo "summary: $ir" >"${2#*=}"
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


def run(judge, command: str) -> tuple[int, dict]:
    """The exit code and the JSON of `judge.py <command>`."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = judge.main(["judge.py", command])
    return code, json.loads(out.getvalue())
