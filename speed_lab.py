"""Bounded, reproducible Monte Carlo efficiency comparison.

This tool is separate from AETHER's production research workflow. All
methods estimate pi from quarter-circle geometry with the same number of
independent sampling units, but different work per unit.
Elapsed time is measured; acceleration is never assumed.
"""

import argparse
import json
import math
import os
import platform
import random
from pathlib import Path
import statistics
import time


MAX_TOTAL_SAMPLES = 2_000_000
MAX_REPLICATES = 1_000
MAX_SAMPLES_PER_METHOD = 100_000
BOOTSTRAP_RESAMPLES = 2_000
ANTITHETIC_VARIANCE_INTERVALS = 16_384
MAX_VARIANCE_QUADRATURE_INTERVALS = 262_144


def _parse_cgroup_v2_cpu_max(value):
    """Parse cgroup v2 cpu.max into a best-effort CPU quota description."""
    if not isinstance(value, str):
        return None
    fields = value.split()
    if len(fields) != 2:
        return None
    quota_text, period_text = fields
    try:
        period = int(period_text)
    except ValueError:
        return None
    if period <= 0:
        return None
    if quota_text == "max":
        return {"cores": None, "source": "cgroup_v2_unlimited"}
    try:
        quota = int(quota_text)
    except ValueError:
        return None
    if quota <= 0:
        return None
    return {"cores": round(quota / period, 3), "source": "cgroup_v2"}


def _parse_cgroup_v1_cpu_quota(quota_text, period_text):
    """Parse the cgroup v1 CFS quota/period files."""
    try:
        quota = int(quota_text)
        period = int(period_text)
    except (TypeError, ValueError):
        return None
    if period <= 0:
        return None
    if quota == -1:
        return {"cores": None, "source": "cgroup_v1_unlimited"}
    if quota <= 0:
        return None
    return {"cores": round(quota / period, 3), "source": "cgroup_v1"}


def _read_cpu_quota():
    """Read visible cgroup CPU quota when the runner exposes it."""
    try:
        result = _parse_cgroup_v2_cpu_max(
            Path("/sys/fs/cgroup/cpu.max").read_text(encoding="utf-8").strip()
        )
        if result is not None:
            return result
    except OSError:
        pass
    try:
        quota = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read_text(encoding="utf-8").strip()
        period = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read_text(encoding="utf-8").strip()
        result = _parse_cgroup_v1_cpu_quota(quota, period)
        if result is not None:
            return result
    except OSError:
        pass
    return {"cores": None, "source": None}


def _read_processor_model():
    """Return a short processor description when the host exposes one."""
    try:
        for line in Path("/proc/cpuinfo").read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            key, separator, value = line.partition(":")
            if separator and key.strip().lower() in ("model name", "hardware"):
                model = value.strip()
                if model:
                    return model[:160]
    except OSError:
        pass
    processor = platform.processor().strip()
    return processor[:160] or None


def _read_cpu_affinity_count():
    """Return the process CPU-affinity width where the OS exposes it."""
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return None


def benchmark_environment():
    """Report non-identifying runtime and best-effort CPU resource context."""
    quota = _read_cpu_quota()
    return {
        "python_version": platform.python_version(),
        "os_family": platform.system(),
        "machine_architecture": platform.machine(),
        "processor_model": _read_processor_model(),
        "logical_cpu_count_reported": os.cpu_count(),
        "process_cpu_affinity_count": _read_cpu_affinity_count(),
        "cgroup_cpu_quota_cores": quota["cores"],
        "cgroup_cpu_quota_source": quota["source"],
        "perf_counter_resolution_seconds": time.get_clock_info("perf_counter").resolution,
        "caveat": (
            "Processor model, affinity and cgroup quota are best-effort metadata; "
            "background load, limits outside the visible cgroup and energy use are "
            "not measured. Timings are not portable hardware benchmarks."
        ),
    }


def _validate_sampling_units(samples):
    """Reject invalid or over-budget counts before entering estimator loops."""
    if isinstance(samples, bool) or not isinstance(samples, int) or samples <= 0:
        raise ValueError("samples must be a positive integer")
    if samples > MAX_TOTAL_SAMPLES:
        raise ValueError(f"samples must not exceed {MAX_TOTAL_SAMPLES:,}")


def circle_hits(samples, rng):
    """Baseline: two uniform random draws per point and an indicator."""
    _validate_sampling_units(samples)
    hits = sum(rng.random() ** 2 + rng.random() ** 2 <= 1 for _ in range(samples))
    return 4.0 * hits / samples


def conditional_1d(samples, rng):
    """Integrate out Y analytically: E[4 * sqrt(1 - X^2)] = pi."""
    _validate_sampling_units(samples)
    total = sum(math.sqrt(1.0 - (x := rng.random()) * x) for _ in range(samples))
    return 4.0 * total / samples


def antithetic_1d(samples, rng):
    """Pair X with 1-X, each marginal uniform, to reduce variance."""
    _validate_sampling_units(samples)
    total = 0.0
    for _ in range(samples):
        x = rng.random()
        total += math.sqrt(1.0 - x * x) + math.sqrt(1.0 - (1.0 - x) ** 2)
    return 2.0 * total / samples


METHODS = {
    "circle_hits": circle_hits,
    "conditional_1d": conditional_1d,
    "antithetic_1d": antithetic_1d,
}


def antithetic_unit_variance_midpoint(intervals=ANTITHETIC_VARIANCE_INTERVALS):
    """Approximate Var[2(sqrt(1-X^2)+sqrt(1-(1-X)^2))] for X~U(0,1).

    Independent antithetic *pairs* are sampling units. Their two function
    evaluations are correlated, so independent-function SE formulas are wrong.
    This fixed-grid quadrature is deterministic, not an exact analytic result.
    """
    if (isinstance(intervals, bool) or not isinstance(intervals, int)
            or not 1 <= intervals <= MAX_VARIANCE_QUADRATURE_INTERVALS):
        raise ValueError(
            f"intervals must be an integer between 1 and {MAX_VARIANCE_QUADRATURE_INTERVALS:,}"
        )
    integral = math.fsum(
        math.sqrt((1.0 - (x := (i + 0.5) / intervals) ** 2)
                  * (1.0 - (1.0 - x) ** 2))
        for i in range(intervals)
    ) / intervals
    return 16.0 / 3.0 + 8.0 * integral - math.pi ** 2


def _percentile_interval(values, quantile):
    """Return a linearly interpolated percentile from a nonempty numeric sequence."""
    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    fraction = position - lower
    estimate = ordered[lower] + (ordered[upper] - ordered[lower]) * fraction
    return estimate


def _bootstrap_uncertainty(errors, durations, seed, resamples=BOOTSTRAP_RESAMPLES):
    """Estimate within-method replicate uncertainty with a paired percentile bootstrap.

    Error and duration are resampled together so their within-replication
    relationship is retained. Intervals describe variation across this run's
    independent replications; they do not measure cross-machine uncertainty.
    """
    if len(errors) != len(durations) or len(errors) < 2:
        raise ValueError("errors and durations must have the same length of at least two")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("bootstrap seed must be an integer")
    if (isinstance(resamples, bool) or not isinstance(resamples, int)
            or not 100 <= resamples <= 10_000):
        raise ValueError("bootstrap resamples must be an integer between 100 and 10,000")
    if any(not math.isfinite(value) for value in errors):
        raise ValueError("bootstrap errors must be finite")
    if any(not math.isfinite(value) or value <= 0 for value in durations):
        raise ValueError("bootstrap durations must be finite and positive")

    rng = random.Random(seed)
    count = len(errors)
    rmse_values = []
    error_time_values = []
    for _ in range(resamples):
        indices = [rng.randrange(count) for _ in range(count)]
        mean_squared_error = math.fsum(errors[index] ** 2 for index in indices) / count
        median_seconds = statistics.median(durations[index] for index in indices)
        rmse_values.append(math.sqrt(mean_squared_error))
        error_time_values.append(mean_squared_error * median_seconds)

    lower_quantile = (1.0 - 0.95) / 2.0
    upper_quantile = 1.0 - lower_quantile
    return {
        "method": "paired_within_method_percentile_bootstrap",
        "confidence_level": 0.95,
        "resamples": resamples,
        "replications": count,
        "rmse": {
            "lower": _percentile_interval(rmse_values, lower_quantile),
            "upper": _percentile_interval(rmse_values, upper_quantile),
        },
        "rmse_squared_median_seconds": {
            "lower": _percentile_interval(error_time_values, lower_quantile),
            "upper": _percentile_interval(error_time_values, upper_quantile),
        },
        "replicate_count_warning": (
            "30 or fewer replications; percentile intervals are exploratory."
            if count <= 30 else None
        ),
        "scope": (
            "Within-method replicate uncertainty only; does not include "
            "cross-machine, processor-quota, energy, or cost variation."
        ),
    }



def _bootstrap_error_time_efficiency(
    baseline_errors,
    baseline_durations,
    candidate_errors,
    candidate_durations,
    seed,
    resamples=BOOTSTRAP_RESAMPLES,
    paired=False,
):
    """Bootstrap the baseline/candidate ratio of RMSE^2 times median duration.

    Paired mode resamples the same replication indices for both methods. Use
    it only when replication indices share a deliberate common-random-number
    block. Independent mode resamples each method's replications separately.
    """
    if len(baseline_errors) != len(baseline_durations) or len(baseline_errors) < 2:
        raise ValueError("baseline errors and durations must have the same length of at least two")
    if len(candidate_errors) != len(candidate_durations) or len(candidate_errors) < 2:
        raise ValueError("candidate errors and durations must have the same length of at least two")
    if paired and len(baseline_errors) != len(candidate_errors):
        raise ValueError("paired bootstrap requires equal baseline and candidate replication counts")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("bootstrap seed must be an integer")
    if (isinstance(resamples, bool) or not isinstance(resamples, int)
            or not 100 <= resamples <= 10_000):
        raise ValueError("bootstrap resamples must be an integer between 100 and 10,000")

    for errors in (baseline_errors, candidate_errors):
        if any(not math.isfinite(value) for value in errors):
            raise ValueError("bootstrap errors must be finite")
    for durations in (baseline_durations, candidate_durations):
        if any(not math.isfinite(value) or value <= 0 for value in durations):
            raise ValueError("bootstrap durations must be finite and positive")

    rng = random.Random(seed)
    ratios = []
    undefined_resamples = 0
    for _ in range(resamples):
        if paired:
            shared_indices = [
                rng.randrange(len(baseline_errors))
                for _ in range(len(baseline_errors))
            ]
            baseline_indices = shared_indices
            candidate_indices = shared_indices
        else:
            baseline_indices = [
                rng.randrange(len(baseline_errors))
                for _ in range(len(baseline_errors))
            ]
            candidate_indices = [
                rng.randrange(len(candidate_errors))
                for _ in range(len(candidate_errors))
            ]

        baseline_mse = math.fsum(
            baseline_errors[index] ** 2 for index in baseline_indices
        ) / len(baseline_indices)
        candidate_mse = math.fsum(
            candidate_errors[index] ** 2 for index in candidate_indices
        ) / len(candidate_indices)
        baseline_metric = baseline_mse * statistics.median(
            baseline_durations[index] for index in baseline_indices
        )
        candidate_metric = candidate_mse * statistics.median(
            candidate_durations[index] for index in candidate_indices
        )
        if candidate_metric <= 0:
            undefined_resamples += 1
            continue
        ratios.append(baseline_metric / candidate_metric)

    interval = None
    if undefined_resamples == 0:
        interval = {
            "lower": _percentile_interval(ratios, 0.025),
            "upper": _percentile_interval(ratios, 0.975),
        }

    return {
        "method": (
            "paired_between_method_percentile_bootstrap"
            if paired else "independent_between_method_percentile_bootstrap"
        ),
        "confidence_level": 0.95,
        "resamples": resamples,
        "valid_resamples": len(ratios),
        "undefined_resamples": undefined_resamples,
        "efficiency_ratio": interval,
        "replications": {
            "baseline": len(baseline_errors),
            "candidate": len(candidate_errors),
        },
        "replicate_count_warning": (
            "30 or fewer replications; percentile interval is exploratory."
            if min(len(baseline_errors), len(candidate_errors)) <= 30 else None
        ),
        "scope": (
            "Interval for baseline RMSE^2 times median duration divided by "
            "candidate RMSE^2 times median duration. Paired mode resamples "
            "shared replication indices; independent mode resamples each "
            "method separately. Within-runner uncertainty only; no "
            "cross-machine, processor-quota, energy, or cost uncertainty."
        ),
    }

def benchmark(samples=10_000, replicates=24, seed=2026):
    """Return reproducible accuracy metrics and measured local timings.

    Monte Carlo error varies with seed, while timing varies with machine load.
    Comparisons use equal sampling-unit counts, not equal CPU work.
    This is a diagnostic benchmark, not proof of universal speedups.
    """
    benchmark_start = time.perf_counter()
    if isinstance(samples, bool) or not isinstance(samples, int) or samples < 1:
        raise ValueError("samples must be a positive integer")
    if isinstance(replicates, bool) or not isinstance(replicates, int) or replicates < 2:
        raise ValueError("replicates must be an integer >= 2")
    if replicates > MAX_REPLICATES:
        raise ValueError(f"replicates must not exceed {MAX_REPLICATES:,}")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    if samples * replicates * len(METHODS) > MAX_TOTAL_SAMPLES:
        raise ValueError(f"total sampling units across all methods must not exceed {MAX_TOTAL_SAMPLES:,}")

    # Report shared reference setup separately from per-method trial timings.
    variance_setup_start = time.perf_counter()
    antithetic_variance = antithetic_unit_variance_midpoint()
    variance_reference_setup_seconds = time.perf_counter() - variance_setup_start
    unit_variances = {
        "circle_hits": 4 * math.pi - math.pi ** 2,
        "conditional_1d": 32 / 3 - math.pi ** 2,
        "antithetic_1d": antithetic_variance,
    }
    results = {}
    trial_data = {
        name: {"estimates": [], "durations": []}
        for name in METHODS
    }
    execution_order = []
    order_rng = random.Random(seed ^ 0x5EED5EED)
    # Interleave methods in a deterministic shuffled order per replication.
    # Each method starts from the same deterministic stream within a replication.
    # This is common-random-number pairing at the replication level; methods
    # consume different draws per unit, so samples are not aligned one-for-one.
    # The between-method bootstrap therefore resamples whole replicate pairs.
    measured_trials_wall_start = time.perf_counter()
    for i in range(replicates):
        names = list(METHODS)
        order_rng.shuffle(names)
        execution_order.append(names)
        for name in names:
            method = METHODS[name]
            rng = random.Random(seed + i * 104729)
            start = time.perf_counter()
            estimate = method(samples, rng)
            elapsed = time.perf_counter() - start
            trial_data[name]["estimates"].append(estimate)
            trial_data[name]["durations"].append(elapsed)
    measured_trials_wall_seconds = time.perf_counter() - measured_trials_wall_start

    for name, data in trial_data.items():
        estimates = data["estimates"]
        durations = data["durations"]
        errors = [estimate - math.pi for estimate in estimates]
        # All replications average independent sampling units. The antithetic
        # unit is a correlated pair, whose variance is integrated numerically.
        unit_variance = unit_variances[name]
        method_index = tuple(METHODS).index(name)
        bootstrap_uncertainty = _bootstrap_uncertainty(
            errors, durations, seed ^ (0xB0075 + 104729 * method_index)
        )
        rmse = math.sqrt(statistics.mean(error * error for error in errors))
        median_time = statistics.median(durations)
        results[name] = {
            "rmse": rmse,
            "bootstrap_uncertainty": bootstrap_uncertainty,
            "mean_absolute_error": statistics.mean(abs(error) for error in errors),
            "average_estimate": statistics.mean(estimates),
            "median_seconds_per_replication": median_time,
            "sampling_units_per_second": samples / median_time if median_time > 0 else None,
            "integrand_evaluations_per_second": (
                samples * (2 if name == "antithetic_1d" else 1) / median_time
                if median_time > 0 else None
            ),
            "random_draws_per_sampling_unit": 2 if name == "circle_hits" else 1,
            "integrand_evaluations_per_sampling_unit": 2 if name == "antithetic_1d" else 1,
            "standard_error_basis": "numerical_midpoint_16384" if name == "antithetic_1d" else "analytic",
            "theoretical_standard_error": math.sqrt(unit_variance / samples),
            # Descriptive, seed-specific error-vs-time metric; lower is better.
            "observed_rmse_squared_seconds": rmse * rmse * median_time,
        }
    baseline_rmse = results["circle_hits"]["rmse"]
    baseline_time = results["circle_hits"]["median_seconds_per_replication"]
    baseline_error_time = results["circle_hits"]["observed_rmse_squared_seconds"]
    baseline_theoretical_error_time = (
        results["circle_hits"]["theoretical_standard_error"] ** 2 * baseline_time
    )
    for value in results.values():
        # Equal-wall-time projection: extrapolate measured per-unit cost linearly.
        # This is NOT a measured fixed-time experiment; startup/cache effects and
        # machine contention can invalidate the projection.
        elapsed = value["median_seconds_per_replication"]
        value["projected_theoretical_se_at_baseline_time"] = (
            value["theoretical_standard_error"] * math.sqrt(elapsed / baseline_time)
            if baseline_time > 0 and elapsed > 0 else None
        )
        value["theoretical_error_time_efficiency_vs_baseline"] = (
            baseline_theoretical_error_time /
            (value["theoretical_standard_error"] ** 2 * elapsed)
            if elapsed > 0 else None
        )
        value["rmse_improvement_factor_vs_baseline"] = baseline_rmse / value["rmse"] if value["rmse"] else None
        value["time_speedup_factor_vs_baseline"] = baseline_time / value["median_seconds_per_replication"] if value["median_seconds_per_replication"] else None
        value["observed_error_time_efficiency_vs_baseline"] = (
            baseline_error_time / value["observed_rmse_squared_seconds"]
            if value["observed_rmse_squared_seconds"] else None
        )

    baseline_data = trial_data["circle_hits"]
    baseline_errors = [
        estimate - math.pi for estimate in baseline_data["estimates"]
    ]
    for name, data in trial_data.items():
        method_index = tuple(METHODS).index(name)
        results[name]["observed_error_time_efficiency_bootstrap"] = (
            _bootstrap_error_time_efficiency(
                baseline_errors,
                baseline_data["durations"],
                [estimate - math.pi for estimate in data["estimates"]],
                data["durations"],
                seed ^ (0xEFF1C1E + 104729 * method_index),
                paired=True,
            )
        )

    report = {
        "environment": benchmark_environment(),
        "variance_reference_setup": {
            "method": "deterministic_midpoint_quadrature",
            "quadrature_points": ANTITHETIC_VARIANCE_INTERVALS,
            "elapsed_seconds": variance_reference_setup_seconds,
            "included_in_per_method_trial_times": False,
        },
        "reference": "pi",
        "end_to_end_wall_seconds": None,
        "shared_setup_wall_seconds": variance_reference_setup_seconds,
        "measured_trials_wall_seconds": measured_trials_wall_seconds,
        "target_value": math.pi,
        "samples_per_replication": samples,
        "replications": replicates,
        "seed": seed,
        "execution_order_by_replication": execution_order,
        "methodology": "Equal independent sampling units, not equal computation; methods are deterministically shuffled and interleaved per replication to reduce fixed-order timing bias. End-to-end wall time includes input validation, variance-reference setup, measured replications, bootstrap calculations, and report-object assembly; it excludes JSON serialization and console output. Measured-trial wall time includes replication scheduling and RNG construction, while per-method durations time only estimator calls. SE is analytic for hit-or-miss and conditional estimators, and a deterministic 16384-point midpoint quadrature approximation for antithetic pairs (two integrand evaluations per unit). Projected equal-wall-time SE and theoretical error-time efficiency use measured median duration per unit and assume linear scaling; they are not measured equal-time trials. Observed RMSE^2 times median wall-time is seed- and machine-specific, not a quantum-speed claim. Each method reports a paired-within-method 95% percentile-bootstrap interval for RMSE and RMSE^2 times median duration. Cross-method observed efficiency ratios use a paired percentile-bootstrap interval, resampling shared per-replication indices because each estimator starts from the same deterministic RNG seed per replication. This is replication-level common-random-number pairing; sampling units are not aligned one-for-one because methods consume different draws per unit. These intervals are exploratory at 30 or fewer replications and do not capture cross-machine uncertainty.",
        "results": results,
    }
    report["end_to_end_wall_seconds"] = time.perf_counter() - benchmark_start
    return report



def allocate_sampling_budget(requested_samples, replicates, calibration_units):
    """Proportionally scale validated method counts within the shared compute cap."""
    if not isinstance(requested_samples, dict) or not requested_samples:
        raise ValueError("requested_samples must be a nonempty dictionary")
    if len(requested_samples) > len(METHODS):
        raise ValueError("requested_samples cannot exceed the number of benchmark methods")
    if (isinstance(replicates, bool) or not isinstance(replicates, int)
            or not 1 <= replicates <= MAX_REPLICATES):
        raise ValueError(f"replicates must be an integer between 1 and {MAX_REPLICATES:,}")
    if (isinstance(calibration_units, bool) or not isinstance(calibration_units, int)
            or not 0 <= calibration_units <= MAX_TOTAL_SAMPLES):
        raise ValueError("calibration_units must be an integer within the shared sampling budget")
    for name, samples in requested_samples.items():
        if name not in METHODS:
            raise ValueError(f"unknown benchmark method: {name!r}")
        if (isinstance(samples, bool) or not isinstance(samples, int)
                or not 1 <= samples <= MAX_TOTAL_SAMPLES):
            raise ValueError("requested sampling units must be positive bounded integers")
    available_units = MAX_TOTAL_SAMPLES - calibration_units
    # Divide the shared remaining budget across replicates, not equally per method;
    # unused capacity from faster methods remains available to the others.
    available_per_replication = available_units // replicates
    requested_total = sum(requested_samples.values())
    if requested_total <= available_per_replication:
        return dict(requested_samples), 1.0
    if requested_total <= 0:
        raise ValueError("requested sampling units must be positive")
    scale = available_per_replication / requested_total
    allocated = {
        # Keep sub-100 requests at their requested size; the 100-unit floor
        # applies only when the caller requested at least 100 units.
        name: min(samples, max(100, math.floor(samples * scale)))
        for name, samples in requested_samples.items()
    }
    while sum(allocated.values()) > available_per_replication:
        largest = max(allocated, key=allocated.get)
        minimum = min(100, requested_samples[largest])
        if allocated[largest] <= minimum:
            raise ValueError("sampling budget is too small for minimum requested method samples")
        allocated[largest] -= 1
    return allocated, scale


def _calibrated_sample_counts(budget_seconds, calibration_median):
    """Return the uncapped calibrated target and the per-method capped request."""
    if not math.isfinite(calibration_median) or calibration_median <= 0:
        raise ValueError("calibration_median must be finite and positive")
    calibrated = max(100, round(1000 * budget_seconds / calibration_median))
    return calibrated, min(MAX_SAMPLES_PER_METHOD, calibrated)


def benchmark_matched_time(budget_seconds=0.02, replicates=8, seed=2026):
    """Calibrate then *measure* independent trials near a common time target.

    Each method gets its own calibrated sample count. The actual wall times
    are recorded, never forced to equal the requested budget. Calibration
    overhead is excluded from trial durations and reported separately.
    """
    benchmark_start = time.perf_counter()
    if (isinstance(budget_seconds, bool) or
            not isinstance(budget_seconds, (int, float)) or
            not math.isfinite(budget_seconds) or
            not 0.005 <= budget_seconds <= 0.25):
        raise ValueError("budget_seconds must be finite and between 0.005 and 0.25")
    if isinstance(replicates, bool) or not isinstance(replicates, int) or not 2 <= replicates <= 30:
        raise ValueError("replicates must be an integer between 2 and 30")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")

    # Report shared reference setup separately from per-method trial timings.
    variance_setup_start = time.perf_counter()
    antithetic_variance = antithetic_unit_variance_midpoint()
    variance_reference_setup_seconds = time.perf_counter() - variance_setup_start
    unit_variances = {
        "circle_hits": 4 * math.pi - math.pi ** 2,
        "conditional_1d": 32 / 3 - math.pi ** 2,
        "antithetic_1d": antithetic_variance,
    }
    results = {}
    calibration_seconds = 0.0
    # Include calibration calls in the global sampling-unit budget.
    calibration_units_per_method = 3 * 1000
    calibration_units = len(METHODS) * calibration_units_per_method
    method_names = list(METHODS)
    method_indices = {name: index for index, name in enumerate(method_names)}

    # Shuffle calibration calls across methods so one method is not always
    # calibrated first under a different warm-up or background-load state.
    calibration_times_by_method = {name: [] for name in method_names}
    calibration_order = [
        (name, trial)
        for name in method_names
        for trial in range(3)
    ]
    # Include order generation, RNG construction, loop overhead, and estimator
    # calls in the full calibration wall-clock measurement.
    calibration_wall_start = time.perf_counter()
    calibration_order_rng = random.Random(seed ^ 0xCA1B4A7E)
    calibration_order_rng.shuffle(calibration_order)
    for name, trial in calibration_order:
        method_index = method_indices[name]
        rng = random.Random(seed + method_index * 1009 + trial)
        start = time.perf_counter()
        METHODS[name](1000, rng)
        calibration_times_by_method[name].append(time.perf_counter() - start)
    calibration_wall_seconds = time.perf_counter() - calibration_wall_start
    # Sum only timed estimator calls so setup overhead remains distinguishable.
    calibration_estimator_seconds = sum(
        sum(times) for times in calibration_times_by_method.values()
    )

    calibrated_samples_by_method = {}
    requested_samples_by_method = {}
    for name, calibration_times in calibration_times_by_method.items():
        calibration_median = statistics.median(calibration_times)
        calibrated, capped_request = _calibrated_sample_counts(
            budget_seconds, calibration_median
        )
        calibrated_samples_by_method[name] = calibrated
        requested_samples_by_method[name] = capped_request
    samples_by_method, budget_scale_factor = allocate_sampling_budget(
        requested_samples_by_method, replicates, calibration_units
    )

    # Interleave measured trials with a deterministic shuffled schedule.
    # Each method retains its own deterministic RNG seed for each replicate.
    trial_data = {name: {"errors": [], "durations": []} for name in method_names}
    measured_trials_wall_start = time.perf_counter()
    trial_order = [
        (name, trial)
        for name in method_names
        for trial in range(replicates)
    ]
    trial_order_rng = random.Random(seed ^ 0x5EED5EED)
    trial_order_rng.shuffle(trial_order)
    for name, trial in trial_order:
        method_index = method_indices[name]
        samples = samples_by_method[name]
        rng = random.Random(seed + 1_000_003 * (trial + 1) + 9973 * method_index)
        start = time.perf_counter()
        estimate = METHODS[name](samples, rng)
        elapsed = time.perf_counter() - start
        trial_data[name]["durations"].append(elapsed)
        trial_data[name]["errors"].append(estimate - math.pi)
    measured_trials_wall_seconds = time.perf_counter() - measured_trials_wall_start

    for name in method_names:
        samples = samples_by_method[name]
        errors = trial_data[name]["errors"]
        durations = trial_data[name]["durations"]
        unit_variance = unit_variances[name]
        bootstrap_uncertainty = _bootstrap_uncertainty(
            errors, durations,
            seed ^ (0xB0075 + 104729 * method_indices[name])
        )
        median_observed = statistics.median(durations)
        rmse = math.sqrt(statistics.mean(error * error for error in errors))
        theoretical_se = math.sqrt(unit_variance / samples)
        results[name] = {
            "sampling_units_per_replication": samples,
            "sampling_units_per_second": (
                samples / median_observed if median_observed > 0 else None
            ),
            "random_draws_per_sampling_unit": 2 if name == "circle_hits" else 1,
            "integrand_evaluations_per_sampling_unit": 2 if name == "antithetic_1d" else 1,
            "random_draws_per_second": (
                samples * (2 if name == "circle_hits" else 1) / median_observed
                if median_observed > 0 else None
            ),
            "integrand_evaluations_per_second": (
                samples * (2 if name == "antithetic_1d" else 1) / median_observed
                if median_observed > 0 else None
            ),
            "rmse": rmse,
            "bootstrap_uncertainty": bootstrap_uncertainty,
            "theoretical_standard_error": theoretical_se,
            "standard_error_basis": (
                "numerical_midpoint_16384" if name == "antithetic_1d" else "analytic"
            ),
            "median_observed_seconds": median_observed,
            "median_time_as_fraction_of_target": median_observed / budget_seconds,
            "observed_rmse_squared_seconds": rmse * rmse * median_observed,
            "theoretical_standard_error_squared_seconds": (
                theoretical_se * theoretical_se * median_observed
            ),
            "min_observed_seconds": min(durations),
            "max_observed_seconds": max(durations),
            # Distinguish the per-method 100k ceiling from global budget scaling.
            "calibrated_sampling_units_per_replication": calibrated_samples_by_method[name],
            "requested_sampling_units_per_replication": requested_samples_by_method[name],
            "per_method_sample_cap_reached": (
                calibrated_samples_by_method[name] > MAX_SAMPLES_PER_METHOD
            ),
            "shared_budget_scaled": samples < requested_samples_by_method[name],
            # Retain the existing key for compatibility; it means shared-budget scaling.
            "sample_cap_reached": samples < requested_samples_by_method[name],
        }

    # Make the accuracy-versus-time tradeoff explicit for each matched-time
    # method. Observed RMSE is seed/replicate-specific; theoretical SE is
    # model-based (with numerical quadrature for antithetic pairs).
    baseline_observed_error_time = results["circle_hits"]["observed_rmse_squared_seconds"]
    baseline_theoretical_error_time = (
        results["circle_hits"]["theoretical_standard_error_squared_seconds"]
    )
    for metrics in results.values():
        metrics["observed_error_time_efficiency_vs_baseline"] = (
            baseline_observed_error_time / metrics["observed_rmse_squared_seconds"]
            if metrics["observed_rmse_squared_seconds"] > 0 else None
        )
        metrics["theoretical_error_time_efficiency_vs_baseline"] = (
            baseline_theoretical_error_time
            / metrics["theoretical_standard_error_squared_seconds"]
            if metrics["theoretical_standard_error_squared_seconds"] > 0 else None
        )

    baseline_data = trial_data["circle_hits"]
    for name in method_names:
        data = trial_data[name]
        method_index = method_indices[name]
        results[name]["observed_error_time_efficiency_bootstrap"] = (
            _bootstrap_error_time_efficiency(
                baseline_data["errors"],
                baseline_data["durations"],
                data["errors"],
                data["durations"],
                seed ^ (0xEFF1C1E + 104729 * method_index),
                paired=(name == "circle_hits"),
            )
        )

    report = {
        "environment": benchmark_environment(),
        "variance_reference_setup": {
            "method": "deterministic_midpoint_quadrature",
            "quadrature_points": ANTITHETIC_VARIANCE_INTERVALS,
            "elapsed_seconds": variance_reference_setup_seconds,
            "included_in_per_method_trial_times": False,
        },
        "reference": "pi",
        "end_to_end_wall_seconds": None,
        "shared_setup_wall_seconds": (
            variance_reference_setup_seconds + calibration_wall_seconds
        ),
        "measured_trials_wall_seconds": measured_trials_wall_seconds,
        "methodology": (
            "Measured trials with separately calibrated sampling-unit counts aimed "
            "at a common wall-time target, not identical elapsed time. Shared-budget "
            "scaling can materially reduce actual times below that target; each method "
            "therefore reports median_time_as_fraction_of_target alongside the global "
            "sampling_budget_scale_factor. Actual elapsed times are measured, not assumed. "
            "Full end-to-end "
            "wall time includes input validation, reference quadrature, calibration, "
            "measured trials, and report assembly. Shared setup is reported separately and is not "
            "allocated to individual methods; per-method error-time ratios exclude "
            "that shared setup and must be interpreted alongside end-to-end time. "
            "Full calibration wall time (including order generation, RNG setup, and estimator calls) "
            "is reported separately from estimator-only calibration time and trial durations. "
            "Calibrated per-method counts are proportionally scaled only if their aggregate exceeds the shared budget; requested and allocated counts are reported. "
            "Method-specific random draws and integrand evaluations per unit are reported; "
            "observed RMSE is seed-specific. Matched-time reports include observed RMSE^2*time "
            "and model-based SE^2*time efficiency ratios versus the hit-or-miss baseline. "
            "Calibration and measured trials are deterministically shuffled across methods to reduce fixed-order timing bias. "
            "Each method also reports a paired-within-method 95% percentile-bootstrap interval across replications for RMSE and RMSE^2 times median duration. Cross-method observed efficiency ratios include a 95% percentile-bootstrap interval, independently resampling each method because matched-time trials use method-specific RNG streams; intervals are exploratory at 30 or fewer replications and do not capture cross-machine uncertainty. No quantum, hardware-independent, or universal speed claim."
        ),
        "target_seconds_per_replication": budget_seconds,
        "replications": replicates,
        "seed": seed,
        "calibration_execution_order": calibration_order,
        "trial_execution_order": trial_order,
        "calibration_wall_seconds": calibration_wall_seconds,
        "calibration_estimator_seconds": calibration_estimator_seconds,
        "calibration_sampling_units": calibration_units,
        "total_sampling_units_including_calibration": (
            calibration_units + replicates * sum(
                item["sampling_units_per_replication"] for item in results.values()
            )
        ),
        "total_random_draws_including_calibration": sum(
            (calibration_units_per_method + replicates * item["sampling_units_per_replication"])
            * (2 if name == "circle_hits" else 1)
            for name, item in results.items()
        ),
        "total_integrand_evaluations_including_calibration": sum(
            (calibration_units_per_method + replicates * item["sampling_units_per_replication"])
            * (2 if name == "antithetic_1d" else 1)
            for name, item in results.items()
        ),
        "sampling_budget_scale_factor": budget_scale_factor,
        "sampling_unit_budget": MAX_TOTAL_SAMPLES,
        "results": results,
    }
    report["end_to_end_wall_seconds"] = time.perf_counter() - benchmark_start
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=10_000)
    parser.add_argument("--replicates", type=int, default=24)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--matched-seconds", type=float, default=None, help="Calibrated wall-time target (0.005 to 0.25 seconds) per method and trial")
    args = parser.parse_args()
    try:
        data = (benchmark_matched_time(args.matched_seconds, args.replicates, args.seed)
                if args.matched_seconds is not None else benchmark(args.samples, args.replicates, args.seed))
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
