#!/usr/bin/env bash
# The judge's tests (scripts/ci/check-challenges.sh runs this after setup.sh).
# Those of the judge's logic use fake binaries and run anywhere; those of the
# real ones are skipped where setup.sh has not left .bin/reference.
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -B -m unittest discover -s judge/tests
