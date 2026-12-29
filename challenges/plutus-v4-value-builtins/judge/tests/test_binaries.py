"""The judge on the real reference, which stands in for the candidate too.

Skipped where setup.sh has not left .bin/reference. A candidate is compiled by
build.sh, so what the broken patches do is for `cb preflight`.
"""
from __future__ import annotations

import pathlib
import shutil
import tempfile
import unittest
from unittest import mock

import fakes

judge = fakes.load_judge()


@unittest.skipUnless(judge.REF_BIN.is_file(), "no .bin/reference: run ./setup.sh (Linux only)")
class Reference(unittest.TestCase):
    def digests(self, seed: int) -> list[tuple[str, str]]:
        workload = judge.generate_workload(seed, include_adversarial=True)
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "verify.wl"
            judge.write_workload_file(workload, path)
            lines = judge._run_bin_lines(judge.REF_BIN, "digest", path, is_ref=True)
        return [(kind, line) for (kind, _), line in zip(workload["ops"], lines, strict=True)]

    def test_it_passes_verify_against_itself(self) -> None:
        with mock.patch.object(judge, "CAND_BIN", judge.REF_BIN):
            for seed in (0, 1, 7, 42, 81):
                result = judge.verify(seed)
                self.assertTrue(result["ok"], result)

    def test_every_seed_has_chains_that_pass_and_chains_that_fail(self) -> None:
        for seed in (0, 1, 7, 42, 81):
            chains = {line.split()[0] for kind, line in self.digests(seed) if kind == "chainNegFilter"}
            self.assertEqual(chains, {"ok", "err"})

    @unittest.skipUnless(shutil.which("valgrind"), "no valgrind")
    def test_callgrind_counts_repeat_and_grow_with_the_work(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "score.wl"
            judge.write_workload_file(judge.generate_workload(1, include_adversarial=False), path)
            load, one, scored, again = (
                judge._callgrind_ir(judge.REF_BIN, path, reps, is_ref=True)
                for reps in (0, 1, judge.CALLGRIND_REPS, judge.CALLGRIND_REPS)
            )
        self.assertLess(load, one)
        self.assertLess(one, scored)
        # Starting the process costs a few thousand instructions more or less each time
        # (addresses, the environment), whatever the repetitions: far below a scored percent.
        self.assertLess(abs(scored - again) / (scored - load), 0.001)

    def test_no_collection_falls_in_the_counted_part(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "score.wl"
            # With GHC's default area 12, 35 and 106 have a major one there.
            for seed in (1, 12, 35, 106):
                judge.write_workload_file(judge.generate_workload(seed, include_adversarial=False), path)
                load, work = (
                    judge._rts_figure(judge.REF_BIN, path, reps, "num_GCs", is_ref=True)
                    for reps in (0, judge.CALLGRIND_REPS)
                )
                self.assertEqual(load, work, seed)


if __name__ == "__main__":
    unittest.main()
