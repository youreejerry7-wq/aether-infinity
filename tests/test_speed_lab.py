"""Non-production benchmark regression tests, standard library only."""

import math
import random
import unittest
from pathlib import Path

from speed_lab import (
    BOOTSTRAP_RESAMPLES,
    MAX_REPLICATES,
    MAX_TOTAL_SAMPLES,
    METHODS,
    allocate_sampling_budget,
    _calibrated_sample_counts,
    _bootstrap_uncertainty,
    _bootstrap_error_time_efficiency,
    antithetic_1d,
    antithetic_unit_variance_midpoint,
    benchmark,
    benchmark_environment,
    benchmark_matched_time,
    _parse_cgroup_v1_cpu_quota,
    _parse_cgroup_v2_cpu_max,
    circle_hits,
    conditional_1d,
)


class CpuEnvironmentMetadataTests(unittest.TestCase):
    def test_cgroup_v2_quota_parser(self):
        self.assertEqual(
            _parse_cgroup_v2_cpu_max("200000 100000"),
            {"cores": 2.0, "source": "cgroup_v2"},
        )
        self.assertEqual(
            _parse_cgroup_v2_cpu_max("max 100000"),
            {"cores": None, "source": "cgroup_v2_unlimited"},
        )
        for invalid in ("", "200000", "bad 100000", "200000 0", "0 100000", None):
            with self.subTest(value=invalid):
                self.assertIsNone(_parse_cgroup_v2_cpu_max(invalid))

    def test_cgroup_v1_quota_parser(self):
        self.assertEqual(
            _parse_cgroup_v1_cpu_quota("150000", "100000"),
            {"cores": 1.5, "source": "cgroup_v1"},
        )
        self.assertEqual(
            _parse_cgroup_v1_cpu_quota("-1", "100000"),
            {"cores": None, "source": "cgroup_v1_unlimited"},
        )
        self.assertIsNone(_parse_cgroup_v1_cpu_quota("150000", "0"))
        self.assertIsNone(_parse_cgroup_v1_cpu_quota("bad", "100000"))

    def test_runtime_report_exposes_optional_cpu_constraints(self):
        environment = benchmark_environment()
        self.assertIn("processor_model", environment)
        self.assertIn("logical_cpu_count_reported", environment)
        self.assertIn("process_cpu_affinity_count", environment)
        self.assertIn("cgroup_cpu_quota_cores", environment)
        self.assertIn("cgroup_cpu_quota_source", environment)
        self.assertTrue(
            environment["processor_model"] is None
            or isinstance(environment["processor_model"], str)
        )
        self.assertTrue(
            environment["process_cpu_affinity_count"] is None
            or environment["process_cpu_affinity_count"] > 0
        )
        self.assertTrue(
            environment["cgroup_cpu_quota_cores"] is None
            or environment["cgroup_cpu_quota_cores"] > 0
        )


class SpeedLabTests(unittest.TestCase):
    def test_per_method_calibration_cap_is_reported_separately(self):
        calibrated, capped = _calibrated_sample_counts(0.25, 0.0005)
        self.assertEqual(calibrated, 500_000)
        self.assertEqual(capped, 100_000)
        self.assertGreater(calibrated, capped)

    def test_methods_have_reasonable_pi_estimates(self):
        for name, method in METHODS.items():
            with self.subTest(name=name):
                self.assertLess(abs(method(20_000, random.Random(88)) - math.pi), 0.10)

    def test_methods_are_reproducible(self):
        for method in (circle_hits, conditional_1d, antithetic_1d):
            self.assertEqual(method(1000, random.Random(42)), method(1000, random.Random(42)))

    def test_benchmark_interleaves_methods_reproducibly(self):
        first = benchmark(samples=300, replicates=6, seed=77)
        second = benchmark(samples=300, replicates=6, seed=77)
        orders = first["execution_order_by_replication"]

        self.assertEqual(orders, second["execution_order_by_replication"])
        self.assertGreater(len({tuple(order) for order in orders}), 1)
        for order in orders:
            self.assertCountEqual(order, METHODS)
        # Execution order must not change the seeded estimator results.
        for name in METHODS:
            self.assertEqual(
                first["results"][name]["average_estimate"],
                second["results"][name]["average_estimate"],
            )

    def test_validation(self):
        for method in METHODS.values():
            for invalid_samples in (0, -1, True, 1.5, "2", None, MAX_TOTAL_SAMPLES + 1):
                with self.subTest(method=method.__name__, samples=invalid_samples):
                    with self.assertRaises(ValueError):
                        method(invalid_samples, random.Random(7))
        for kwargs in (
            {"samples": 0},
            {"replicates": 1},
            # Tiny sample counts must not permit unbounded result/order arrays.
            {"samples": 1, "replicates": MAX_REPLICATES + 1},
            {"samples": MAX_TOTAL_SAMPLES, "replicates": 2},
            # Each of the three methods counts against the shared budget.
            {"samples": 250_000, "replicates": 3},
            {"samples": True},
            {"seed": 0.3},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                benchmark(**kwargs)

    def test_bootstrap_uncertainty_is_reproducible_and_validated(self):
        errors = [-0.2, 0.1, -0.05, 0.3, -0.1, 0.04]
        durations = [0.010, 0.012, 0.009, 0.011, 0.010, 0.013]
        first = _bootstrap_uncertainty(errors, durations, seed=19, resamples=250)
        second = _bootstrap_uncertainty(errors, durations, seed=19, resamples=250)
        self.assertEqual(first, second)
        self.assertEqual(first["method"], "paired_within_method_percentile_bootstrap")
        self.assertEqual(first["confidence_level"], 0.95)
        self.assertEqual(first["resamples"], 250)
        self.assertEqual(first["replications"], len(errors))
        self.assertIsNotNone(first["replicate_count_warning"])
        for interval in (first["rmse"], first["rmse_squared_median_seconds"]):
            self.assertLessEqual(interval["lower"], interval["upper"])
            self.assertTrue(math.isfinite(interval["lower"]))
            self.assertTrue(math.isfinite(interval["upper"]))
        self.assertIn("cross-machine", first["scope"])

        invalid_cases = (
            (errors[:-1], durations, 19, 250),
            ([0.1], [0.01], 19, 250),
            (errors, [0.01, 0.01, 0.01, 0.01, 0.01, 0.0], 19, 250),
            (errors, durations, True, 250),
            (errors, durations, 19, 99),
        )
        for invalid in invalid_cases:
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    _bootstrap_uncertainty(*invalid)

    def test_benchmark_reports_valid_comparative_metrics(self):
        result = benchmark(samples=1000, replicates=3, seed=2)
        self.assertEqual(result["samples_per_replication"], 1000)
        self.assertEqual(result["replications"], 3)
        self.assertEqual(set(result["results"]), set(METHODS))
        for metrics in result["results"].values():
            self.assertTrue(math.isfinite(metrics["rmse"]))
            self.assertGreaterEqual(metrics["median_seconds_per_replication"], 0)
            self.assertGreater(metrics["rmse_improvement_factor_vs_baseline"], 0)
            uncertainty = metrics["bootstrap_uncertainty"]
            self.assertEqual(uncertainty["resamples"], BOOTSTRAP_RESAMPLES)
            self.assertEqual(uncertainty["replications"], 3)
            self.assertLessEqual(uncertainty["rmse"]["lower"], uncertainty["rmse"]["upper"])
            cross_method = metrics["observed_error_time_efficiency_bootstrap"]
            self.assertEqual(
                cross_method["method"],
                "paired_between_method_percentile_bootstrap",
            )
            self.assertIsNotNone(cross_method["efficiency_ratio"])

    def test_analytic_errors_and_observed_error_time_are_explicit(self):
        data = benchmark(samples=1000, replicates=4, seed=17)
        metrics = data["results"]
        self.assertAlmostEqual(
            metrics["circle_hits"]["theoretical_standard_error"],
            math.sqrt((4 * math.pi - math.pi ** 2) / 1000),
        )
        self.assertAlmostEqual(
            metrics["conditional_1d"]["theoretical_standard_error"],
            math.sqrt((32 / 3 - math.pi ** 2) / 1000),
        )
        self.assertLess(
            metrics["conditional_1d"]["theoretical_standard_error"],
            metrics["circle_hits"]["theoretical_standard_error"],
        )
        # Independent 50-digit integration gives the correlated pair variance
        # 0.1097258464920044562. The 16,384-point midpoint rule differs by
        # about 6.57e-7, so keep the regression tolerance tight but realistic.
        self.assertAlmostEqual(
            metrics["antithetic_1d"]["theoretical_standard_error"] ** 2 * 1000,
            0.10972584649200446,
            delta=0.000001,
        )
        self.assertLess(
            metrics["antithetic_1d"]["theoretical_standard_error"],
            metrics["conditional_1d"]["theoretical_standard_error"],
        )
        self.assertEqual(metrics["antithetic_1d"]["standard_error_basis"], "numerical_midpoint_16384")
        self.assertEqual(metrics["antithetic_1d"]["integrand_evaluations_per_sampling_unit"], 2)
        self.assertEqual(metrics["circle_hits"]["standard_error_basis"], "analytic")
        self.assertAlmostEqual(
            metrics["circle_hits"]["observed_error_time_efficiency_vs_baseline"], 1.0,
        )
        for result in metrics.values():
            self.assertAlmostEqual(
                result["observed_rmse_squared_seconds"],
                result["rmse"] ** 2 * result["median_seconds_per_replication"],
            )
            self.assertGreater(result["observed_error_time_efficiency_vs_baseline"], 0)

    def test_equal_wall_time_projection_is_labeled_and_algebraically_consistent(self):
        data = benchmark(samples=2000, replicates=4, seed=13)
        results = data["results"]
        baseline = results["circle_hits"]
        baseline_time = baseline["median_seconds_per_replication"]
        self.assertGreater(baseline_time, 0)
        self.assertAlmostEqual(
            baseline["projected_theoretical_se_at_baseline_time"],
            baseline["theoretical_standard_error"], places=12,
        )
        self.assertAlmostEqual(
            baseline["theoretical_error_time_efficiency_vs_baseline"], 1.0,
            places=12,
        )
        for name, metrics in results.items():
            with self.subTest(name=name):
                expected = metrics["theoretical_standard_error"] * math.sqrt(
                    metrics["median_seconds_per_replication"] / baseline_time
                )
                self.assertAlmostEqual(
                    metrics["projected_theoretical_se_at_baseline_time"],
                    expected, places=12,
                )
                self.assertGreater(metrics["theoretical_error_time_efficiency_vs_baseline"], 0)
        self.assertIn("not measured equal-time trials", data["methodology"])

    def test_standard_errors_scale_with_independent_units(self):
        small = benchmark(samples=400, replicates=2, seed=9)
        large = benchmark(samples=1600, replicates=2, seed=9)
        for name in METHODS:
            with self.subTest(name=name):
                self.assertAlmostEqual(
                    small["results"][name]["theoretical_standard_error"],
                    2 * large["results"][name]["theoretical_standard_error"],
                    places=12,
                )


    def test_fixed_sample_report_includes_end_to_end_wall_time(self):
        report = benchmark(samples=200, replicates=2, seed=19)

        self.assertGreater(report["end_to_end_wall_seconds"], 0)
        self.assertGreater(report["measured_trials_wall_seconds"], 0)
        self.assertEqual(
            report["shared_setup_wall_seconds"],
            report["variance_reference_setup"]["elapsed_seconds"],
        )
        self.assertGreaterEqual(
            report["end_to_end_wall_seconds"],
            report["shared_setup_wall_seconds"] + report["measured_trials_wall_seconds"],
        )

    def test_matched_time_trials_are_bounded_and_labeled(self):
        data = benchmark_matched_time(budget_seconds=0.005, replicates=2, seed=31)
        self.assertEqual(data["replications"], 2)
        self.assertEqual(data["seed"], 31)
        self.assertEqual(len(data["calibration_execution_order"]), 9)
        self.assertEqual(len(data["trial_execution_order"]), len(METHODS) * 2)
        for name in METHODS:
            self.assertEqual(
                sum(item[0] == name for item in data["calibration_execution_order"]),
                3,
            )
            self.assertEqual(
                sum(item[0] == name for item in data["trial_execution_order"]),
                2,
            )
        repeated = benchmark_matched_time(budget_seconds=0.005, replicates=2, seed=31)
        self.assertEqual(data["calibration_execution_order"], repeated["calibration_execution_order"])
        self.assertEqual(data["trial_execution_order"], repeated["trial_execution_order"])
        self.assertIn("shuffled", data["methodology"])
        self.assertIn("not identical elapsed time", data["methodology"])
        self.assertGreater(data["calibration_wall_seconds"], 0)
        self.assertGreater(data["calibration_estimator_seconds"], 0)
        self.assertGreaterEqual(
            data["calibration_wall_seconds"],
            data["calibration_estimator_seconds"],
        )
        self.assertTrue(math.isfinite(data["end_to_end_wall_seconds"]))
        self.assertGreater(data["end_to_end_wall_seconds"], 0)
        self.assertAlmostEqual(
            data["shared_setup_wall_seconds"],
            data["variance_reference_setup"]["elapsed_seconds"]
            + data["calibration_wall_seconds"],
            places=9,
        )
        self.assertGreaterEqual(
            data["end_to_end_wall_seconds"],
            data["shared_setup_wall_seconds"]
            + data["measured_trials_wall_seconds"],
        )
        self.assertEqual(set(data["results"]), set(METHODS))
        total_units = 0
        for name, metrics in data["results"].items():
            with self.subTest(name=name):
                n = metrics["sampling_units_per_replication"]
                total_units += n * data["replications"]
                self.assertGreaterEqual(n, 100)
                self.assertLessEqual(n, 100_000)
                self.assertLessEqual(
                    n, metrics["requested_sampling_units_per_replication"]
                )
                self.assertEqual(
                    metrics["sample_cap_reached"],
                    n < metrics["requested_sampling_units_per_replication"],
                )
                self.assertEqual(
                    metrics["shared_budget_scaled"],
                    n < metrics["requested_sampling_units_per_replication"],
                )
                self.assertEqual(
                    metrics["per_method_sample_cap_reached"],
                    metrics["calibrated_sampling_units_per_replication"] > 100_000,
                )
                self.assertGreaterEqual(
                    metrics["calibrated_sampling_units_per_replication"],
                    metrics["requested_sampling_units_per_replication"],
                )
                self.assertGreater(metrics["median_observed_seconds"], 0)
                self.assertAlmostEqual(
                    metrics["median_time_as_fraction_of_target"],
                    metrics["median_observed_seconds"] / data["target_seconds_per_replication"],
                )
                self.assertGreater(metrics["median_time_as_fraction_of_target"], 0)
                self.assertLessEqual(metrics["min_observed_seconds"],
                                     metrics["median_observed_seconds"])
                self.assertLessEqual(metrics["median_observed_seconds"],
                                     metrics["max_observed_seconds"])
                self.assertTrue(math.isfinite(metrics["rmse"]))
                self.assertGreater(metrics["theoretical_standard_error"], 0)
                uncertainty = metrics["bootstrap_uncertainty"]
                self.assertEqual(uncertainty["replications"], data["replications"])
                self.assertLessEqual(uncertainty["rmse"]["lower"], uncertainty["rmse"]["upper"])
                self.assertAlmostEqual(
                    metrics["observed_rmse_squared_seconds"],
                    metrics["rmse"] ** 2 * metrics["median_observed_seconds"],
                )
                self.assertAlmostEqual(
                    metrics["theoretical_standard_error_squared_seconds"],
                    metrics["theoretical_standard_error"] ** 2
                    * metrics["median_observed_seconds"],
                )
                self.assertGreater(
                    metrics["observed_error_time_efficiency_vs_baseline"], 0
                )
                self.assertGreater(
                    metrics["theoretical_error_time_efficiency_vs_baseline"], 0
                )
                cross_method = metrics["observed_error_time_efficiency_bootstrap"]
                expected_bootstrap = (
                    "paired_between_method_percentile_bootstrap"
                    if name == "circle_hits"
                    else "independent_between_method_percentile_bootstrap"
                )
                self.assertEqual(cross_method["method"], expected_bootstrap)
                self.assertIsNotNone(cross_method["efficiency_ratio"])
                expected_basis = (
                    "numerical_midpoint_16384" if name == "antithetic_1d" else "analytic"
                )
                self.assertEqual(metrics["standard_error_basis"], expected_basis)
                expected_draws = 2 if name == "circle_hits" else 1
                expected_evaluations = 2 if name == "antithetic_1d" else 1
                self.assertEqual(metrics["random_draws_per_sampling_unit"], expected_draws)
                self.assertEqual(metrics["integrand_evaluations_per_sampling_unit"], expected_evaluations)
                self.assertAlmostEqual(
                    metrics["random_draws_per_second"] * metrics["median_observed_seconds"],
                    n * expected_draws, places=6,
                )
                self.assertAlmostEqual(
                    metrics["integrand_evaluations_per_second"] * metrics["median_observed_seconds"],
                    n * expected_evaluations, places=6,
                )
        self.assertAlmostEqual(
            data["results"]["circle_hits"]["observed_error_time_efficiency_vs_baseline"],
            1.0,
        )
        self.assertAlmostEqual(
            data["results"]["circle_hits"]["theoretical_error_time_efficiency_vs_baseline"],
            1.0,
        )
        expected_random_draws = sum(
            (3_000 + data["replications"] * item["sampling_units_per_replication"])
            * (2 if name == "circle_hits" else 1)
            for name, item in data["results"].items()
        )
        expected_integrand_evaluations = sum(
            (3_000 + data["replications"] * item["sampling_units_per_replication"])
            * (2 if name == "antithetic_1d" else 1)
            for name, item in data["results"].items()
        )
        self.assertEqual(data["total_random_draws_including_calibration"], expected_random_draws)
        self.assertEqual(data["total_integrand_evaluations_including_calibration"], expected_integrand_evaluations)
        self.assertLessEqual(total_units, MAX_TOTAL_SAMPLES)
        self.assertEqual(data["calibration_sampling_units"], 9_000)
        self.assertEqual(data["total_sampling_units_including_calibration"],
                         total_units + data["calibration_sampling_units"])
        self.assertLessEqual(data["total_sampling_units_including_calibration"],
                             data["sampling_unit_budget"])
        self.assertEqual(data["sampling_unit_budget"], MAX_TOTAL_SAMPLES)
        self.assertGreater(data["sampling_budget_scale_factor"], 0.0)
        self.assertLessEqual(data["sampling_budget_scale_factor"], 1.0)

    def test_shared_budget_rejects_invalid_inputs(self):
        invalid_cases = (
            ({}, 1, 0),
            ([], 1, 0),
            ({"circle_hits": 0}, 1, 0),
            ({"circle_hits": -1}, 1, 0),
            ({"circle_hits": True}, 1, 0),
            ({"circle_hits": 1.5}, 1, 0),
            ({"circle_hits": MAX_TOTAL_SAMPLES + 1}, 1, 0),
            ({"circle_hits": 1}, 0, 0),
            ({"circle_hits": 1}, True, 0),
            ({"circle_hits": 1}, MAX_REPLICATES + 1, 0),
            ({"circle_hits": 1}, 1, -1),
            ({"circle_hits": 1}, 1, MAX_TOTAL_SAMPLES + 1),
            ({"": 1}, 1, 0),
            ({"unknown_method": 1}, 1, 0),
            ({1: 1}, 1, 0),
            ({"a": 1, "b": 1, "c": 1, "d": 1}, 1, 0),
        )
        for requested, replicates, calibration_units in invalid_cases:
            with self.subTest(
                requested=requested,
                replicates=replicates,
                calibration_units=calibration_units,
            ):
                with self.assertRaises(ValueError):
                    allocate_sampling_budget(requested, replicates, calibration_units)

    def test_shared_budget_scales_aggregate_only_when_needed(self):
        requested = {
            "circle_hits": 32_431,
            "conditional_1d": 60_000,
            "antithetic_1d": 38_831,
        }
        allocated, scale = allocate_sampling_budget(requested, 15, 9_000)
        self.assertEqual(scale, 1.0)
        self.assertEqual(allocated, requested)
        self.assertLessEqual(9_000 + 15 * sum(allocated.values()), MAX_TOTAL_SAMPLES)

        oversized = {name: 100_000 for name in METHODS}
        replicates = 15
        allocated, scale = allocate_sampling_budget(oversized, replicates, 9_000)
        self.assertLess(scale, 1.0)
        self.assertTrue(all(allocated[name] < oversized[name] for name in oversized))
        total = 9_000 + replicates * sum(allocated.values())
        self.assertLessEqual(total, MAX_TOTAL_SAMPLES)
        # Integer per-replication allocation can leave fewer than one
        # sampling unit per method per replicate unused.
        self.assertLess(MAX_TOTAL_SAMPLES - total, replicates * len(METHODS))
        self.assertGreaterEqual(min(allocated.values()), 100)

    def test_shared_budget_never_inflates_small_requested_method(self):
        requested = {
            "circle_hits": 1,
            "conditional_1d": MAX_TOTAL_SAMPLES,
            "antithetic_1d": MAX_TOTAL_SAMPLES,
        }
        allocated, scale = allocate_sampling_budget(requested, 1, 9_000)
        self.assertLess(scale, 1.0)
        self.assertEqual(allocated["circle_hits"], 1)
        for name, count in allocated.items():
            self.assertLessEqual(count, requested[name])
        self.assertGreaterEqual(allocated["conditional_1d"], 100)
        self.assertGreaterEqual(allocated["antithetic_1d"], 100)
        self.assertLessEqual(sum(allocated.values()), MAX_TOTAL_SAMPLES - 9_000)

    def test_matched_time_rejects_unbounded_inputs(self):
        for kwargs in (
            {"budget_seconds": 0},
            {"budget_seconds": 0.5},
            {"budget_seconds": float("nan")},
            {"budget_seconds": True},
            {"replicates": 1},
            {"replicates": 31},
            {"replicates": True},
            {"seed": 1.1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                benchmark_matched_time(**kwargs)

    def test_runtime_context_and_measured_sampling_throughput(self):
        # These metrics describe this machine/run, not a universal speedup.
        reports = [
            benchmark(samples=300, replicates=2, seed=5),
            benchmark_matched_time(budget_seconds=0.005, replicates=2, seed=5),
        ]
        for report in reports:
            with self.subTest(mode=report["methodology"][:32]):
                env = report["environment"]
                self.assertTrue(env["python_version"])
                self.assertTrue(env["os_family"])
                self.assertTrue(env["machine_architecture"])
                self.assertGreater(env["perf_counter_resolution_seconds"], 0)
                self.assertIn("not measured", env["caveat"])
                for name, metrics in report["results"].items():
                    n = metrics.get(
                        "sampling_units_per_replication",
                        report.get("samples_per_replication"),
                    )
                    duration = metrics.get(
                        "median_observed_seconds",
                        metrics.get("median_seconds_per_replication"),
                    )
                    self.assertGreater(duration, 0)
                    self.assertAlmostEqual(
                        metrics["sampling_units_per_second"] * duration,
                        n, places=6,
                    )
                    if "integrand_evaluations_per_second" in metrics:
                        evaluations_per_unit = 2 if name == "antithetic_1d" else 1
                        self.assertAlmostEqual(
                            metrics["integrand_evaluations_per_second"] * duration,
                            n * evaluations_per_unit, places=6,
                        )

    def test_does_not_write_research_archive(self):
        # Compare bytes, not just existence: the benchmark must never mutate
        # the scheduled synthetic archive or its historical records.
        before = Path("data/research.json")
        before_bytes = before.read_bytes() if before.exists() else None
        benchmark(samples=100, replicates=2)
        after_bytes = before.read_bytes() if before.exists() else None
        self.assertEqual(after_bytes, before_bytes)


    def test_calibration_wall_time_includes_rng_setup_and_loop_overhead(self):
        """Report full calibration wall time and estimator-only time separately."""
        from unittest.mock import patch
        import speed_lab

        events = []
        ticks = iter(range(1000))

        def fake_clock():
            events.append("clock")
            return next(ticks) * 0.001

        class TrackingRandom:
            def __init__(self, seed):
                events.append("rng")

            def shuffle(self, values):
                # Keep this test focused on the order and timing boundaries.
                values.reverse()

            def randrange(self, stop):
                # Deterministic bootstrap index for the mocked random generator.
                return 0

        def stub_method(samples, rng):
            events.append("method")
            return math.pi

        methods = {
            "circle_hits": stub_method,
            "conditional_1d": stub_method,
            "antithetic_1d": stub_method,
        }
        with patch.object(speed_lab, "METHODS", methods), \
             patch.object(speed_lab.time, "perf_counter", side_effect=fake_clock), \
             patch.object(speed_lab.random, "Random", TrackingRandom):
            report = speed_lab.benchmark_matched_time(
                budget_seconds=0.005, replicates=2, seed=1
            )

        # The first clock starts end-to-end timing before input validation;
        # the next two bracket quadrature and the fourth starts calibration.
        self.assertEqual(events[:4], ["clock", "clock", "clock", "clock"])
        # Each calibration estimator timer still excludes its RNG construction.
        self.assertEqual(events[5:17], ["rng", "clock", "method", "clock"] * 3)
        self.assertGreater(report["calibration_wall_seconds"],
                           report["calibration_estimator_seconds"])


    def test_antithetic_variance_quadrature_runs_once_per_report(self):
        from unittest.mock import patch
        import speed_lab

        with patch.object(speed_lab, "antithetic_unit_variance_midpoint", return_value=0.109) as estimate:
            benchmark(samples=100, replicates=2, seed=11)
            estimate.assert_called_once_with()

        with patch.object(speed_lab, "antithetic_unit_variance_midpoint", return_value=0.109) as estimate:
            benchmark_matched_time(budget_seconds=0.005, replicates=2, seed=11)
            estimate.assert_called_once_with()


    def test_variance_reference_setup_cost_is_reported_separately(self):
        reports = (
            benchmark(samples=100, replicates=2, seed=5),
            benchmark_matched_time(budget_seconds=0.005, replicates=2, seed=5),
        )
        for report in reports:
            setup = report["variance_reference_setup"]
            self.assertEqual(setup["method"], "deterministic_midpoint_quadrature")
            self.assertEqual(setup["quadrature_points"], 16_384)
            self.assertGreaterEqual(setup["elapsed_seconds"], 0.0)
            self.assertFalse(setup["included_in_per_method_trial_times"])


    def test_matched_time_reports_shared_setup_and_end_to_end_wall_time(self):
        report = benchmark_matched_time(budget_seconds=0.005, replicates=2, seed=19)

        shared_setup = (
            report["variance_reference_setup"]["elapsed_seconds"]
            + report["calibration_wall_seconds"]
        )
        self.assertGreater(report["end_to_end_wall_seconds"], 0)
        self.assertGreater(report["measured_trials_wall_seconds"], 0)
        self.assertEqual(report["shared_setup_wall_seconds"], shared_setup)
        self.assertGreaterEqual(
            report["end_to_end_wall_seconds"],
            report["shared_setup_wall_seconds"] + report["measured_trials_wall_seconds"],
        )




class CrossMethodEfficiencyBootstrapTests(unittest.TestCase):
    def test_paired_bootstrap_reports_reproducible_efficiency_ratio(self):
        baseline_errors = [2.0, -2.0, 2.0, -2.0]
        candidate_errors = [1.0, -1.0, 1.0, -1.0]
        baseline_durations = [0.01] * 4
        candidate_durations = [0.01] * 4
        first = _bootstrap_error_time_efficiency(
            baseline_errors, baseline_durations,
            candidate_errors, candidate_durations,
            seed=19, resamples=200, paired=True,
        )
        second = _bootstrap_error_time_efficiency(
            baseline_errors, baseline_durations,
            candidate_errors, candidate_durations,
            seed=19, resamples=200, paired=True,
        )
        self.assertEqual(first, second)
        self.assertEqual(first["method"], "paired_between_method_percentile_bootstrap")
        self.assertEqual(first["efficiency_ratio"], {"lower": 4.0, "upper": 4.0})
        self.assertEqual(first["valid_resamples"], 200)
        self.assertEqual(first["undefined_resamples"], 0)
        self.assertIsNotNone(first["replicate_count_warning"])

    def test_independent_bootstrap_includes_duration_tradeoff(self):
        result = _bootstrap_error_time_efficiency(
            [2.0, -2.0, 2.0, -2.0], [0.01] * 4,
            [1.0, -1.0, 1.0, -1.0], [0.005] * 4,
            seed=23, resamples=200, paired=False,
        )
        self.assertEqual(
            result["method"],
            "independent_between_method_percentile_bootstrap",
        )
        self.assertEqual(result["efficiency_ratio"], {"lower": 8.0, "upper": 8.0})
        self.assertEqual(result["valid_resamples"], 200)

    def test_30_replications_are_still_marked_exploratory_at_boundary(self):
        errors = [1.0 if index % 2 == 0 else -1.0 for index in range(30)]
        durations = [0.01 + index * 0.00001 for index in range(30)]

        within = _bootstrap_uncertainty(
            errors, durations, seed=31, resamples=100
        )
        between = _bootstrap_error_time_efficiency(
            errors, durations,
            [error / 2 for error in errors], durations,
            seed=32, resamples=100, paired=True,
        )
        self.assertIn("30 or fewer replications", within["replicate_count_warning"])
        self.assertIn("30 or fewer replications", between["replicate_count_warning"])

        above_boundary = _bootstrap_uncertainty(
            errors + [0.25], durations + [0.01], seed=33, resamples=100
        )
        self.assertIsNone(above_boundary["replicate_count_warning"])

        above_boundary_between = _bootstrap_error_time_efficiency(
            errors + [0.25], durations + [0.01],
            [error / 2 for error in errors] + [0.125], durations + [0.01],
            seed=34, resamples=100, paired=True,
        )
        self.assertIsNone(above_boundary_between["replicate_count_warning"])

    def test_zero_candidate_error_marks_ratio_interval_undefined(self):
        result = _bootstrap_error_time_efficiency(
            [1.0, -1.0, 1.0, -1.0], [0.01] * 4,
            [0.0, 0.0, 0.0, 0.0], [0.01] * 4,
            seed=29, resamples=100, paired=False,
        )
        self.assertIsNone(result["efficiency_ratio"])
        self.assertEqual(result["valid_resamples"], 0)
        self.assertEqual(result["undefined_resamples"], 100)

    def test_between_method_bootstrap_validates_inputs(self):
        valid_errors = [1.0, -1.0]
        valid_durations = [0.01, 0.02]
        invalid_cases = (
            (valid_errors[:1], valid_durations[:1], valid_errors, valid_durations, 7, 100, False),
            (valid_errors, valid_durations, valid_errors[:1], valid_durations[:1], 7, 100, True),
            (valid_errors, valid_durations, [float("nan"), 1.0], valid_durations, 7, 100, False),
            (valid_errors, [0.01, 0.0], valid_errors, valid_durations, 7, 100, False),
            (valid_errors, valid_durations, valid_errors, valid_durations, True, 100, False),
            (valid_errors, valid_durations, valid_errors, valid_durations, 7, 99, False),
        )
        for args in invalid_cases:
            with self.subTest(args=args), self.assertRaises(ValueError):
                _bootstrap_error_time_efficiency(*args)


    def test_fixed_sample_methods_share_replication_rng_stream_for_paired_bootstrap(self):
        """Paired resampling uses shared replication seeds, not aligned sample units."""
        from unittest.mock import patch
        import speed_lab

        first_draws = {name: [] for name in METHODS}

        def make_method(name):
            def stub(samples, rng):
                first_draws[name].append(rng.random())
                return math.pi + 0.001 * rng.random()
            return stub

        stub_methods = {name: make_method(name) for name in METHODS}
        with patch.object(speed_lab, "METHODS", stub_methods):
            report = benchmark(samples=10, replicates=4, seed=20261126)

        # Each method starts from the same seed for a replication, creating a
        # common-random-number pair. Draw counts differ by method, so pairing
        # is at the replication level rather than one-to-one sample alignment.
        for replication in range(4):
            draws = [first_draws[name][replication] for name in METHODS]
            self.assertTrue(all(value == draws[0] for value in draws[1:]))

        for name in METHODS:
            self.assertEqual(
                report["results"][name]["observed_error_time_efficiency_bootstrap"]["method"],
                "paired_between_method_percentile_bootstrap",
            )


class AntitheticVarianceQuadratureTests(unittest.TestCase):
    def test_variance_quadrature_is_stable_when_grid_is_doubled(self):
        coarse = antithetic_unit_variance_midpoint(16_384)
        fine = antithetic_unit_variance_midpoint(32_768)
        self.assertGreater(coarse, 0.0)
        self.assertGreater(fine, 0.0)
        # The fixed 16,384-point reference changes by less than 5e-7
        # when the midpoint grid is doubled; this is below the reported
        # bootstrap uncertainty scale, but the value remains an approximation.
        self.assertLess(abs(coarse - fine), 5e-7)




if __name__ == "__main__":
    unittest.main()
