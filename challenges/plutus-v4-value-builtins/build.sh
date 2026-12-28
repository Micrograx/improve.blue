#!/usr/bin/env bash
# Builds .bin/candidate, offline, in the toolchain that setup.sh left: the only
# step that compiles submission code. cb runs it from the workspace with
# candidate/ holding the patched copy of baseline/, whose source policy
# ([haskell] in challenge.toml) it has checked.
#
# In CI this runs in the build sandbox: no network, the workspace read-only but
# for .bin/candidate, which cb creates beforehand, and writes to the toolchain
# go to an overlay that is gone afterwards. Elsewhere they stay, which does no
# harm: both editable files are written anew each time.
#
# From Cerkoryn's scaffold for this challenge, Apache-2.0 (NOTICE).
set -euo pipefail
cd "$(dirname "$0")"

D=$HOME/.cache/cb-plutus-v4-value-builtins
src=plutus-core/src/PlutusCore

[ -f "$D/KEY" ] && [ -x .bin/reference ] || {
    echo "build.sh: no toolchain: run ./setup.sh first" >&2
    exit 1
}
exec 9>"$D/build.lock" # one build at a time in this toolchain
flock 9

for f in Value.hs Arrays.hs; do
    [ -f "candidate/$src/$f" ] && [ ! -L "candidate/$src/$f" ] || {
        echo "build.sh: no candidate/$src/$f: the candidate is a patched copy of baseline/" >&2
        exit 1
    }
    # An unchanged file keeps its time, which cabal looks at.
    to=$D/plutus/cand/plutus-core/$src/$f
    cmp -s "candidate/$src/$f" "$to" || cp "candidate/$src/$f" "$to"
done

# in_env <command>...: runs it in plutus/, in the environment that setup.sh built in.
# shellcheck disable=SC2016 # for the inner shell
in_env() { env -i HOME="$HOME" bash -c '. "$0" && cd "$1" && shift && "$@"' "$D/env" "$D/plutus" "$@"; }

log=$(mktemp)
trap 'rm -f "$log"' EXIT
in_env cabal build -v1 --offline --project-file=cabal.project.cand --builddir=dist-cand \
    exe:plutus-v4-value-harness 2>&1 | tee "$log" || {
    # cb's reason for a failed build is stderr's last lines: GHC's first error.
    grep -m 1 -A 2 ': error' "$log" >&2 || tail -n 3 "$log" >&2
    exit 1
}
# Onto the file that is there, which the sandbox has mounted.
cp "$(in_env cabal list-bin -v0 --offline --project-file=cabal.project.cand --builddir=dist-cand exe:plutus-v4-value-harness)" .bin/candidate
chmod 755 .bin/candidate
