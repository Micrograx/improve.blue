"""The judge's own logic, on fake binaries (fakes.py)."""
from __future__ import annotations

import os
import pathlib
import tempfile
import unittest
from unittest import mock

import fakes

judge = fakes.load_judge()


class Outcome(unittest.TestCase):
    """What cb makes of it: preflight.rs, verify_infra and bench_error."""

    def assert_refused(self, command: str) -> str:
        code, out, _ = fakes.run_all(judge, command)
        self.assertEqual(code, 1, out)
        self.assertNotIn("infra", out)
        if command == "verify":
            self.assertIs(out["ok"], False)
        detail = out["detail" if command == "verify" else "error"]
        self.assertIn("candidate", detail)
        return detail

    def assert_infra(self, command: str) -> str:
        code, out, err = fakes.run_all(judge, command)
        self.assertEqual((code, out.get("infra")), (2, True), out)
        if command == "verify":
            self.assertIs(out["ok"], False)
        # cb quotes stderr alone when a score fails.
        self.assertEqual(err.count("\n"), 1, err)
        self.assertTrue(err.startswith("judge.py: "), err)
        return out["detail" if command == "verify" else "error"] + err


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

    def test_the_pass_on_values_by_insert_coin_is_compared_too(self) -> None:
        for behaviour in ("wrong-digest-by-insertCoin", "lazy-by-insertCoin"):
            with self.subTest(behaviour), fakes.installed(judge, candidate=behaviour):
                code, out = fakes.run(judge, "verify")
                self.assertEqual((code, out["ok"]), (1, False), out)
                self.assertIn("on Values by insertCoin", out["detail"])

    def test_no_seed_and_no_binary_are_infra(self) -> None:
        with fakes.installed(judge):
            with mock.patch.dict(os.environ):
                del os.environ["CB_SEED"]
                code, out = fakes.run(judge, "verify")
            self.assertEqual((code, out["infra"]), (2, True), out)
            with mock.patch.object(judge, "CAND_BIN", pathlib.Path("/nonexistent/candidate")):
                code, out = fakes.run(judge, "verify")
            self.assertEqual((code, out["infra"]), (2, True), out)


class Score(Outcome):
    def test_speedup_is_the_ratio_of_the_counts_without_loading_and_building(self) -> None:
        with fakes.installed(judge):
            code, out = fakes.run(judge, "score")
        self.assertEqual(code, 0, out)
        metrics = out["metrics"]
        self.assertEqual((metrics["speedup"], metrics["guard"]), (2.0, "pass"))
        self.assertEqual((metrics["instructions"], metrics["reference_instructions"]), (1000, 2000))
        self.assertEqual((metrics["build_instructions"], metrics["reference_build_instructions"]), (1500, 1500))

    def test_a_dearer_build_is_counted_and_a_cheaper_one_earns_nothing(self) -> None:
        for behaviour, build, instructions in (("builds-dear", 1800, 1300), ("builds-cheap", 1300, 1000)):
            with self.subTest(behaviour), fakes.installed(judge, candidate=behaviour):
                code, out = fakes.run(judge, "score")
                self.assertEqual(code, 0, out)
                metrics = out["metrics"]
                self.assertEqual((metrics["build_instructions"], metrics["instructions"]), (build, instructions))
                self.assertEqual(metrics["speedup"], round(2000 / instructions, 6))

    def test_the_counted_runs_have_room_for_no_collection_and_the_others_ghcs_default(self) -> None:
        area = ["+RTS", "-A256m", "-RTS"]
        with fakes.installed(judge), fakes.recorded(judge) as seen, mock.patch.dict(os.environ, CB_PER_BUILTIN="1"):
            fakes.run(judge, "verify")
            fakes.run(judge, "score")
        counted = [c for c in seen if c[0] == "valgrind"]
        # Both programs, with the operations and without, for the score and each builtin.
        self.assertEqual(len(counted), 4 * (1 + len(judge.BUILTINS_ALL)))
        for command in counted:
            self.assertEqual(command[-3:], area, command)
            self.assertNotIn("+RTS", command[:-3])
        self.assertEqual({c[4] for c in counted}, {"bench", "build"})
        others = [c for c in seen if c[0] != "valgrind" and "--machine-readable" not in c]
        self.assertEqual({c[1] for c in others}, {"digest", "nf", "time"})
        for command in others:
            self.assertNotIn("+RTS", command)

    def test_what_both_allocate_is_shown_without_loading_and_ranks_nothing(self) -> None:
        with fakes.installed(judge):
            code, out = fakes.run(judge, "score")
        self.assertEqual(code, 0, out)
        metrics = out["metrics"]
        self.assertEqual((metrics["allocated"], metrics["reference_allocated"]), (7000, 3000))
        self.assertEqual((metrics["speedup"], metrics["guard"]), (2.0, "pass"))

    def test_an_allocation_that_is_none_is_a_fault_of_whose_it_was(self) -> None:
        for behaviour in ("allocates-nothing", "allocates-without-a-figure", "allocates-an-odd-figure"):
            with self.subTest(behaviour):
                with fakes.installed(judge, candidate=behaviour):
                    self.assertIn("allocat", self.assert_refused("score"))
                with fakes.installed(judge, reference=behaviour):
                    self.assertIn("allocat", self.assert_infra("score"))

    def test_what_a_program_says_it_allocates_is_not_believed(self) -> None:
        with fakes.installed(judge, candidate="says-it-allocates-1"):
            code, out = fakes.run(judge, "score")
        self.assertEqual((code, out["metrics"]["allocated"]), (0, 7000), out)

    def test_a_candidate_that_does_no_counted_work_is_refused(self) -> None:
        with fakes.installed(judge, candidate="no-work"):
            self.assert_refused("score")
        with fakes.installed(judge, reference="no-work"):
            self.assert_infra("score")


class Fault(Outcome):
    """A failure or a hang is the candidate's (refused) or the reference's (infra)."""

    # What misbehaves: the behaviour, the command that meets it, by which
    # program it runs, and the seconds that the judge gives one such run.
    HANGS = (
        ("digest-hangs", "verify", "binary", 120),
        ("callgrind-hangs", "score", "valgrind", 300),
        ("time-hangs", "score", "binary", 15),
    )
    FAILURES = (("digest-fails", "verify"), ("callgrind-fails", "score"), ("time-fails", "score"))

    def test_candidate_failure_is_a_refusal(self) -> None:
        for behaviour, command in self.FAILURES:
            with self.subTest(behaviour), fakes.installed(judge, candidate=behaviour):
                self.assertIn("no luck", self.assert_refused(command))

    def test_reference_failure_is_infra(self) -> None:
        for behaviour, command in self.FAILURES:
            with self.subTest(behaviour), fakes.installed(judge, reference=behaviour):
                self.assertIn("no luck", self.assert_infra(command))

    def test_a_callgrind_run_without_a_total_is_a_fault_of_whose_it_was(self) -> None:
        with fakes.installed(judge, candidate="callgrind-no-total"):
            self.assertIn("no total", self.assert_refused("score"))
        with fakes.installed(judge, reference="callgrind-no-total"):
            self.assertIn("no total", self.assert_infra("score"))

    def test_candidate_hang_is_a_refusal(self) -> None:
        for behaviour, command, program, limit in self.HANGS:
            with self.subTest(behaviour), fakes.installed(judge, candidate=behaviour):
                with fakes.impatient(judge, "candidate", program) as given:
                    self.assert_refused(command)
                self.assertEqual({*given}, {limit})

    def test_reference_hang_is_infra(self) -> None:
        for behaviour, command, program, limit in self.HANGS:
            with self.subTest(behaviour), fakes.installed(judge, reference=behaviour):
                with fakes.impatient(judge, "reference", program) as given:
                    self.assert_infra(command)
                self.assertEqual({*given}, {limit})

    def test_a_time_that_is_none_is_a_fault_of_who_reports_it(self) -> None:
        for times in ("", "1", "1 1 1", "soon 1", "0 1", "1 0", "1 -0.1", "nan 1", "1 inf", r"1 \377"):
            with self.subTest(times):
                with fakes.installed(judge, candidate=f"time-prints-{times}"):
                    self.assert_refused("score")
                with fakes.installed(judge, reference=f"time-prints-{times}"):
                    self.assert_infra("score")

    def test_a_program_that_writes_without_end_is_stopped(self) -> None:
        with fakes.installed(judge, candidate="writes-without-end"):
            self.assertLess(len(self.assert_refused("score")), 500)
        with fakes.installed(judge, reference="writes-without-end"):
            self.assert_infra("score")

    def test_the_judges_own_error_is_infra(self) -> None:
        full = OSError(28, "No space left on device")
        for command in ("verify", "score"):
            with self.subTest(command), fakes.installed(judge), mock.patch.object(
                judge, "write_workload_file", side_effect=full
            ):
                self.assertIn("No space left", self.assert_infra(command))


class WallGuard(unittest.TestCase):
    """The scaffold's paired blocks, on made-up times."""

    def test_a_timed_run_is_600_repetitions(self) -> None:
        # cb runs the judge with an empty environment: the default counts.
        self.assertEqual(judge.WALL_REPS, 600)

    @staticmethod
    def guard(times):
        return judge.run_paired_wall_guard(times, blocks=4, max_dispersion=0.08)

    def test_order_is_bccb_cbbc_after_one_warm_up_each(self) -> None:
        seen: list[bool] = []

        def times(is_cand: bool) -> float:
            seen.append(is_cand)
            return (0.8, 2.4) if is_cand else (1.0, 3.0)

        info = self.guard(times)
        bccb, cbbc = [False, True, True, False], [True, False, False, True]
        self.assertEqual(seen, [True, False] + bccb + cbbc + cbbc + bccb)
        self.assertEqual((info["guard"], info["wall_speedup"]), ("pass", 1.25))
        for name in ("wall_rel_mad_candidate", "wall_rel_mad_reference", "wall_cross_block"):
            self.assertEqual(info[name], 0.0)

    def test_the_floor_is_0_92_and_a_regression_is_not_tried_again(self) -> None:
        for reference, guard in ((0.91, "regressed"), (0.93, "pass")):
            info = self.guard(lambda is_cand: (1.0 if is_cand else reference, 0.0))
            self.assertEqual((info["guard"], info["wall_attempts"]), (guard, 1))

    def test_the_operations_are_held_to_it_alone_and_with_making_their_values(self) -> None:
        # 20% slower operations are 5% of the whole; dear Values can hide behind fast operations.
        for candidate, wall_speedup in (((1.2, 3.0), 0.8333), ((0.5, 4.0), 0.8889)):
            info = self.guard(lambda is_cand: candidate if is_cand else (1.0, 3.0))
            self.assertEqual((info["guard"], info["wall_speedup"]), ("regressed", wall_speedup))

    def test_noise_is_unstable_after_three_attempts(self) -> None:
        calls = iter(range(10_000))
        info = self.guard(lambda _: (1.28 if next(calls) % 2 else 0.78, 3.0))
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
