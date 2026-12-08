"""
Evidently-backed decision logic for ``evaluate gate``.

Pure functions over parsed Evidently reports, so they can be tested against recorded
snapshots. Results are ``pass`` | ``warning`` | ``fail`` | ``insufficient-evidence``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from .evidently_backend import EvidentlyReport, MetricResult, TestResult, numeric

JOB_ROOT_TAG = "aip.job.root"
JOB_NODE_TAG = "aip.job.node"
OBSERVED_AT_TAG = "aip.observed_at"
SAMPLE_COUNT_TAG = "sample_count"
DEFAULT_SERIES = "default"
SERIES_LABEL = "regression_name"

RESULT_PASS = "pass"
RESULT_WARNING = "warning"
RESULT_FAIL = "fail"
RESULT_INSUFFICIENT = "insufficient-evidence"

# Direction used by beat / max_regression when a rule does not set one.
DEFAULT_DIRECTIONS = {
    "MAE": "minimize",
    "RMSE": "minimize",
    "MAPE": "minimize",
    "AbsMaxError": "minimize",
    "R2Score": "maximize",
}
V2_KEYS = {"version", "min_sample_count", "on_missing_series", "metrics"}
RULE_KEYS = {"metric", "series", "value", "labels", "min", "max", "beat", "max_regression", "direction"}
MISSING_SERIES_ACTIONS = {"skip", RESULT_INSUFFICIENT}


@dataclass(frozen=True)
class Reason:
    code: str
    message: str


@dataclass(frozen=True)
class MaxRegression:
    series: str
    relative: Optional[float] = None
    absolute: Optional[float] = None


@dataclass(frozen=True)
class Rule:
    key: str
    metric: str
    series: str = DEFAULT_SERIES
    value: Optional[str] = None
    labels: dict[str, str] = field(default_factory=dict)
    min: Optional[float] = None
    max: Optional[float] = None
    beat: Optional[str] = None
    max_regression: Optional[MaxRegression] = None
    direction: Optional[str] = None


@dataclass(frozen=True)
class GateConfig:
    rules: tuple[Rule, ...]
    version: Optional[str] = None
    min_sample_count: Optional[int] = None
    on_missing_series: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Check:
    rule: str
    check: str
    actual: Optional[float]
    threshold: str
    status: str


@dataclass
class GateOutcome:
    result: str
    reasons: list[Reason]
    checks: list[Check] = field(default_factory=list)
    tests: list[TestResult] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{where} must be a finite number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{where} must be a finite number") from None
    if not math.isfinite(number):
        raise ValueError(f"{where} must be a finite number")
    return number


def _rule(key: str, spec: Any) -> Rule:
    if not isinstance(spec, dict):
        raise ValueError(f"thresholds for {key!r} must be a mapping")
    unknown = sorted(set(spec) - RULE_KEYS)
    if unknown:
        raise ValueError(f"unsupported key(s) for {key!r}: {', '.join(unknown)}")
    raw_metric = spec.get("metric")
    if raw_metric is None:
        metric = key
    elif isinstance(raw_metric, str) and raw_metric.strip():
        metric = raw_metric.strip()
    else:
        raise ValueError(f"metric for {key!r} must be a non-empty string")
    raw_series = spec.get("series")
    if raw_series is None:
        series = DEFAULT_SERIES
    elif isinstance(raw_series, str) and raw_series.strip():
        series = raw_series.strip()
    else:
        raise ValueError(f"series for {key!r} must be a non-empty string")
    labels = spec.get("labels") or {}
    if not isinstance(labels, dict):
        raise ValueError(f"labels for {key!r} must be a mapping")
    direction = spec.get("direction")
    if direction is not None and direction not in {"minimize", "maximize"}:
        raise ValueError(f"direction for {key!r} must be minimize or maximize")

    max_regression = None
    if "max_regression" in spec:
        raw = spec["max_regression"]
        if not isinstance(raw, dict) or not raw.get("series"):
            raise ValueError(f"max_regression for {key!r} needs a series")
        bounds = {"relative", "absolute"} & set(raw)
        if len(bounds) != 1 or set(raw) - {"series", "relative", "absolute"}:
            raise ValueError(f"max_regression for {key!r} needs exactly one of relative or absolute")
        bound = bounds.pop()
        amount = _number(raw[bound], f"max_regression.{bound} for {key!r}")
        if amount < 0:
            raise ValueError(f"max_regression.{bound} for {key!r} must be non-negative")
        max_regression = MaxRegression(series=str(raw["series"]), **{bound: amount})

    beat = str(spec["beat"]) if spec.get("beat") is not None else None
    if (beat or max_regression) and not (direction or DEFAULT_DIRECTIONS.get(metric)):
        raise ValueError(f"{key!r} needs direction: minimize|maximize for beat/max_regression")
    rule = Rule(
        key=key,
        metric=metric,
        series=series,
        value=str(spec["value"]) if spec.get("value") is not None else None,
        labels={str(k): str(v) for k, v in labels.items()},
        min=_number(spec["min"], f"min for {key!r}") if "min" in spec else None,
        max=_number(spec["max"], f"max for {key!r}") if "max" in spec else None,
        beat=beat,
        max_regression=max_regression,
        direction=direction,
    )
    if rule.min is None and rule.max is None and not rule.beat and not rule.max_regression:
        raise ValueError(f"{key!r} needs at least one of min, max, beat or max_regression")
    return rule


def load_gate_config(raw: Any) -> GateConfig:
    """Parse a thresholds file: flat ``metric: {min, max}`` (v1) or the v2 layout with ``metrics:``."""
    if not isinstance(raw, dict) or not raw:
        raise ValueError("thresholds file must be a non-empty mapping")
    if "metrics" not in raw:
        return GateConfig(rules=tuple(_rule(str(k), v) for k, v in raw.items()))

    unknown = sorted(set(raw) - V2_KEYS)
    if unknown:
        raise ValueError(f"unsupported thresholds key(s): {', '.join(unknown)}")
    metrics = raw["metrics"]
    if not isinstance(metrics, dict) or not metrics:
        raise ValueError("metrics must be a non-empty mapping")
    min_samples = raw.get("min_sample_count")
    if min_samples is not None and (isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1):
        raise ValueError("min_sample_count must be a positive integer")
    on_missing = raw.get("on_missing_series") or {}
    if not isinstance(on_missing, dict) or any(v not in MISSING_SERIES_ACTIONS for v in on_missing.values()):
        raise ValueError("on_missing_series values must be skip or insufficient-evidence")
    return GateConfig(
        rules=tuple(_rule(str(k), v) for k, v in metrics.items()),
        version=str(raw["version"]) if raw.get("version") is not None else None,
        min_sample_count=min_samples,
        on_missing_series={str(k): str(v) for k, v in on_missing.items()},
    )


def parse_expected_tags(text: Optional[str]) -> dict[str, str]:
    """Parse newline-separated ``key=value`` pairs."""
    expected: dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key:
            raise ValueError("expected-tags lines must have the form key=value")
        if key in expected:
            raise ValueError(f"expected-tags repeats key {key!r}")
        expected[key] = value.strip()
    return expected


# ---------------------------------------------------------------------------
# Report selection and evidence validation
# ---------------------------------------------------------------------------

def _as_utc(moment: datetime) -> datetime:
    # Evidently stores naive publisher-local timestamps; Azure ML jobs run in UTC.
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def newest_first(reports: list[EvidentlyReport]) -> list[EvidentlyReport]:
    """Return the reports sorted by timestamp, newest first; reports without one sort last."""
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(reports, key=lambda r: _as_utc(r.timestamp) if r.timestamp else epoch, reverse=True)


def select_report(
    reports: list[EvidentlyReport],
    *,
    report_tag: Optional[str],
    run_id: Optional[str],
    child_run_name: Optional[str],
) -> Optional[EvidentlyReport]:
    """Return the newest report matching the tag and job identity, or None."""
    matches = newest_first([
        report for report in reports
        if (not report_tag or report_tag in report.tags)
        and (not run_id or report.metadata.get(JOB_ROOT_TAG) == run_id)
        and (not child_run_name or report.metadata.get(JOB_NODE_TAG) == child_run_name)
    ])
    return matches[0] if matches else None


def sample_count(report: EvidentlyReport, metrics: list[MetricResult]) -> Optional[float]:
    if SAMPLE_COUNT_TAG in report.metadata:
        return numeric(report.metadata[SAMPLE_COUNT_TAG])
    row_counts = [m for m in metrics if m.name == "RowCount" and not m.params]
    return numeric(row_counts[0].value) if len(row_counts) == 1 else None


def check_sample_count(
    report: EvidentlyReport, metrics: list[MetricResult], min_sample_count: Optional[int]
) -> list[Reason]:
    """Return a reason when the report has fewer than ``min_sample_count`` samples or no count."""
    if min_sample_count is None:
        return []
    count = sample_count(report, metrics)
    if count is None:
        return [Reason(
            "missing_sample_count",
            f"report has no {SAMPLE_COUNT_TAG} metadata or RowCount metric",
        )]
    if count < min_sample_count:
        return [Reason(
            "insufficient_samples",
            f"sample count {count:g} is below {min_sample_count}",
        )]
    return []


def validate_evidence(
    report: EvidentlyReport,
    metrics: list[MetricResult],
    *,
    expected_tags: dict[str, str],
    max_age: timedelta,
    min_sample_count: Optional[int],
    now: Optional[datetime] = None,
) -> list[Reason]:
    """Return reasons why the report cannot be trusted for a gate decision."""
    reasons: list[Reason] = []
    for key, expected in expected_tags.items():
        actual = report.metadata.get(key)
        if actual != expected:
            reasons.append(Reason(
                f"tag_mismatch:{key}",
                f"{key}: expected {expected!r}, got {actual!r}",
            ))

    reference_time = _as_utc(now) if now is not None else datetime.now(timezone.utc)
    observed_raw = report.metadata.get(OBSERVED_AT_TAG)
    if observed_raw:
        try:
            observed = datetime.fromisoformat(observed_raw.replace("Z", "+00:00"))
            if observed.tzinfo is None:
                raise ValueError
        except ValueError:
            reasons.append(Reason("invalid_observed_at", f"{OBSERVED_AT_TAG} must be timezone-aware ISO 8601"))
            observed = None
        if observed and observed > reference_time + timedelta(minutes=5):
            reasons.append(Reason("future_evidence", f"{OBSERVED_AT_TAG} is in the future"))
    else:
        observed = _as_utc(report.timestamp) if report.timestamp else None
        if observed is None:
            reasons.append(Reason("missing_timestamp", "report has no timestamp"))
    if observed and reference_time - observed > max_age:
        reasons.append(Reason(
            "stale_evidence",
            f"report observed at {observed.isoformat()} is older than {int(max_age.total_seconds() // 60)} minutes",
        ))

    reasons.extend(check_sample_count(report, metrics, min_sample_count))
    return reasons


# ---------------------------------------------------------------------------
# Thresholds and tests
# ---------------------------------------------------------------------------

def find_value(
    metrics: list[MetricResult], rule: Rule, series: str
) -> tuple[Optional[float], Optional[str]]:
    """Return (value, None) or (None, problem) where problem is missing|ambiguous|invalid."""
    matches = [
        m for m in metrics
        if m.name == rule.metric
        and all(str(m.params.get(k)) == v for k, v in rule.labels.items())
    ]
    if any(SERIES_LABEL in m.params for m in matches):
        matches = [m for m in matches if str(m.params.get(SERIES_LABEL)) == series]
    elif series != DEFAULT_SERIES:
        matches = []
    if not matches:
        return None, "missing"
    if len(matches) > 1:
        return None, "ambiguous"
    raw = matches[0].value
    if isinstance(raw, dict):
        key = rule.value or ("mean" if "mean" in raw else None)
        if key is None or key not in raw:
            return None, "ambiguous"
        raw = raw[key]
    value = numeric(raw)
    return (value, None) if value is not None else (None, "invalid")


def _fmt(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:.4g}"


def evaluate_thresholds(
    metrics: list[MetricResult], config: GateConfig
) -> tuple[list[Check], list[Reason], list[Reason]]:
    """Return (checks, failures, insufficient-evidence reasons)."""
    checks: list[Check] = []
    failures: list[Reason] = []
    insufficient: list[Reason] = []

    for rule in config.rules:
        actual, problem = find_value(metrics, rule, rule.series)
        if problem:
            code = "missing_metric" if problem == "missing" else f"{problem}_metric"
            insufficient.append(Reason(
                f"{code}:{rule.key}",
                f"{rule.metric} (series {rule.series!r}, labels {rule.labels}) is {problem} in the report",
            ))
            checks.append(Check(rule.key, "value", None, "", "MISSING"))
            continue

        if rule.min is not None:
            ok = actual >= rule.min
            checks.append(Check(rule.key, "min", actual, f">= {rule.min:g}", "PASS" if ok else "FAIL"))
            if not ok:
                failures.append(Reason(f"below_min:{rule.key}", f"{rule.key} {actual:.4g} < min {rule.min:g}"))
        if rule.max is not None:
            ok = actual <= rule.max
            checks.append(Check(rule.key, "max", actual, f"<= {rule.max:g}", "PASS" if ok else "FAIL"))
            if not ok:
                failures.append(Reason(f"above_max:{rule.key}", f"{rule.key} {actual:.4g} > max {rule.max:g}"))

        minimize = (rule.direction or DEFAULT_DIRECTIONS.get(rule.metric)) == "minimize"
        comparisons = []
        if rule.beat:
            comparisons.append(("beat", rule.beat))
        if rule.max_regression:
            comparisons.append(("max_regression", rule.max_regression.series))
        for kind, series in comparisons:
            baseline, problem = find_value(metrics, rule, series)
            if problem:
                if config.on_missing_series.get(series) == "skip":
                    checks.append(Check(rule.key, f"{kind} {series}", actual, "series absent", "SKIPPED"))
                else:
                    insufficient.append(Reason(
                        f"missing_series:{rule.key}:{series}",
                        f"{rule.metric} for series {series!r} is {problem} in the report",
                    ))
                    checks.append(Check(rule.key, f"{kind} {series}", actual, "series absent", "MISSING"))
                continue
            if kind == "beat":
                ok = actual < baseline if minimize else actual > baseline
                threshold = f"{'<' if minimize else '>'} {_fmt(baseline)} ({series})"
                code, verb = f"not_better_than:{rule.key}:{series}", "does not beat"
            else:
                bound = rule.max_regression
                margin = bound.absolute if bound.absolute is not None else abs(baseline) * bound.relative
                limit = baseline + margin if minimize else baseline - margin
                ok = actual <= limit if minimize else actual >= limit
                threshold = f"{'<=' if minimize else '>='} {_fmt(limit)} ({series} {_fmt(baseline)})"
                code, verb = f"regression_vs:{rule.key}:{series}", "regressed beyond tolerance against"
            checks.append(Check(rule.key, f"{kind} {series}", actual, threshold, "PASS" if ok else "FAIL"))
            if not ok:
                failures.append(Reason(code, f"{rule.key} {actual:.4g} {verb} {series} {baseline:.4g}"))
    return checks, failures, insufficient


def evaluate_tests(tests: list[TestResult]) -> tuple[list[Reason], list[Reason], list[Reason]]:
    """Return (failures, warnings, insufficient-evidence reasons) from Evidently test outcomes.

    SKIPPED tests are ignored, but at least one test must have run; any status other than
    SUCCESS, FAIL, WARNING or SKIPPED is untrusted evidence.
    """
    by_status: dict[str, list[Reason]] = {"FAIL": [], "WARNING": [], "ERROR": []}
    unknown: list[Reason] = []
    evaluated = 0
    for test in tests:
        if test.status in {"SUCCESS", "FAIL", "WARNING"}:
            evaluated += 1
        if test.status in by_status:
            by_status[test.status].append(
                Reason(f"test_{test.status.lower()}:{test.metric}", test.description or test.name)
            )
        elif test.status not in {"SUCCESS", "SKIPPED"}:
            unknown.append(Reason(
                f"test_unknown_status:{test.metric}",
                f"{test.name}: unrecognised status {test.status or '(missing)'!r}",
            ))
    insufficient = by_status["ERROR"] + unknown
    if not evaluated:
        insufficient.append(Reason("no_tests", "the report contains no evaluated Evidently tests"))
    return by_status["FAIL"], by_status["WARNING"], insufficient


def decide(failures: list[Reason], warnings: list[Reason], insufficient: list[Reason]) -> str:
    if insufficient:
        return RESULT_INSUFFICIENT
    if failures:
        return RESULT_FAIL
    if warnings:
        return RESULT_WARNING
    return RESULT_PASS
