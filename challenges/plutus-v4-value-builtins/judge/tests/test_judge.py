"""The judge's own logic, on fake binaries (fakes.py)."""
from __future__ import annotations

import os
import pathlib
import tempfile
import unittest
from unittest import mock

import fakes

judge = fakes.load_judge()


class Verify(unittest.TestCase):
    def test_a_good_candidate_passes(self) -> None:
        with fakes.installed(judge):
            code, out = fakes.run(judge, "verify")
        self.assertEqual((code, out["ok"]), (0, True), out)

    def test_another_digest_is_refused(self) -> None:
        with fakes.installed(judge, candidate="wrong-digest"):
            code, out = fakes.run(judge, "verify")
        self.assertEqual((code, out["ok"]), (1, False), out)
        self.assertIn("mismatches", out["detail"])
        self.assertNotIn("infra", out)

    def test_a_thunk_that_the_reference_does_not_leave_is_refused(self) -> None:
        with fakes.installed(judge, candidate="lazy"):
            code, out = fakes.run(judge, "verify")
        self.assertEqual((code, out["ok"]), (1, False), out)
        self.assertIn("excess thunks", out["detail"])

    def test_no_seed_and_no_binary_are_infra(self) -> None:
        with fakes.installed(judge):
            with mock.patch.dict(os.environ):
                del os.environ["CB_SEED"]
                code, out = fakes.run(judge, "verify")
            self.assertEqual((code, out["infra"]), (2, True), out)
            with mock.patch.object(judge, "CAND_BIN", pathlib.Path("/nonexistent/candidate")):
                code, out = fakes.run(judge, "verify")
            self.assertEqual((code, out["infra"]), (2, True), out)


class Score(unittest.TestCase):
    def test_speedup_is_the_ratio_of_the_counts_without_loading(self) -> None:
        with fakes.installed(judge):
            code, out = fakes.run(judge, "score")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["metrics"]["speedup"], 2.0)
        self.assertEqual(out["metrics"]["guard"], "pass")

    # cb counts an `error` without `"infra": true` as a refusal (preflight.rs, bench_error).
    def test_candidate_callgrind_failure_is_a_refusal(self) -> None:
        with fakes.installed(judge, candidate="callgrind-fails"):
            code, out = fakes.run(judge, "score")
        self.assertEqual(code, 1, out)
        self.assertNotIn("infra", out)
        self.assertIn("candidate", out["error"])
        self.assertIn("no luck", out["error"])

    def test_reference_callgrind_failure_is_infra(self) -> None:
        with fakes.installed(judge, reference="callgrind-fails"):
            code, out = fakes.run(judge, "score")
        self.assertEqual((code, out.get("infra")), (2, True), out)
        self.assertIn("reference", out["error"])

    def score_with_one_that_hangs(self, role: str) -> tuple[int, dict]:
        """Score, not waiting the 300 s that the judge gives the binary that hangs."""
        real_run = judge.subprocess.run
        given = []

        def run(cmd, **options):
            if cmd[0] == "valgrind" and cmd[3].endswith(f"/{role}"):
                given.append(options["timeout"])
                options["timeout"] = 1
            return real_run(cmd, **options)

        with fakes.installed(judge, **{role: "callgrind-hangs"}), mock.patch.object(
            judge.subprocess, "run", run
        ):
            result = fakes.run(judge, "score")
        self.assertEqual(given, [300])
        return result

    def test_candidate_callgrind_timeout_is_a_refusal(self) -> None:
        code, out = self.score_with_one_that_hangs("candidate")
        self.assertEqual(code, 1, out)
        self.assertNotIn("infra", out)
        self.assertIn("candidate", out["error"])

    def test_reference_callgrind_timeout_is_infra(self) -> None:
        code, out = self.score_with_one_that_hangs("reference")
        self.assertEqual((code, out.get("infra")), (2, True), out)


class WallGuard(unittest.TestCase):
    """The scaffold's paired blocks, on made-up times."""

    @staticmethod
    def guard(times):
        return judge.run_paired_wall_guard(times, blocks=4, max_dispersion=0.08)

    def test_order_is_bccb_cbbc_after_one_warm_up_each(self) -> None:
        seen: list[bool] = []

        def times(is_cand: bool) -> float:
            seen.append(is_cand)
            return 0.8 if is_cand else 1.0

        info = self.guard(times)
        bccb, cbbc = [False, True, True, False], [True, False, False, True]
        self.assertEqual(seen, [True, False] + bccb + cbbc + cbbc + bccb)
        self.assertEqual((info["guard"], info["wall_speedup"]), ("pass", 1.25))
        for name in ("wall_rel_mad_candidate", "wall_rel_mad_reference", "wall_cross_block"):
            self.assertEqual(info[name], 0.0)

    def test_the_floor_is_0_92_and_a_regression_is_not_tried_again(self) -> None:
        info = self.guard(lambda is_cand: 1.0 if is_cand else 0.91)
        self.assertEqual((info["guard"], info["wall_attempts"]), ("regressed", 1))
        info = self.guard(lambda is_cand: 1.0 if is_cand else 0.93)
        self.assertEqual((info["guard"], info["wall_attempts"]), ("pass", 1))

    def test_noise_is_unstable_after_three_attempts(self) -> None:
        calls = iter(range(10_000))
        info = self.guard(lambda _: 1.28 if next(calls) % 2 else 0.78)
        self.assertEqual((info["guard"], info["wall_attempts"]), ("unstable", 3))

    def test_rel_mad(self) -> None:
        self.assertAlmostEqual(judge.rel_mad([10.0, 10.0, 10.0, 10.0]), 0.0)
        self.assertAlmostEqual(judge.rel_mad([9.0, 10.0, 10.0, 11.0]), 0.05)


class Workload(unittest.TestCase):
    def test_the_seed_decides_it(self) -> None:
        one, again, two = (judge.generate_workload(s, include_adversarial=True) for s in (1, 1, 2))
        self.assertEqual(one, again)
        self.assertNotEqual(one["vals"][1], two["vals"][1])

    def test_the_file_has_every_builtin_and_the_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "verify.wl"
            judge.write_workload_file(judge.generate_workload(1, include_adversarial=True), path)
            text = path.read_text(encoding="utf-8")
        for op in judge.BUILTINS_ALL + ("chainNegFilter", "valueDataBoundary"):
            self.assertIn(f"\nOP {op} ", text)
        for line in (
            "DEFVAL_GEN 33 256 4 5",
            "OP keepPolicies 9 NONE",  # no policies, and the empty policy alone
            "OP keepPolicies 9 _",
            "OP multiIndexArrayScattered 1 ",
            "OP lookupCoin 34 _ _",
            "OP dropPolicies 34 _",
            f"OP multiIndexArray 1 {1 << 64}",
        ):
            self.assertIn(line, text)

    def test_every_seed_has_values_with_lovelace_and_no_negative_amount(self) -> None:
        for seed in (0, 1, 7, 42, 81):
            vals = judge.generate_workload(seed, include_adversarial=True)["vals"]
            for vid in (34, 35, 36, 37):
                self.assertEqual(list(vals[vid][b""]), [b""])
                self.assertTrue(all(q > 0 for m in vals[vid].values() for q in m.values()))


if __name__ == "__main__":
    unittest.main()
