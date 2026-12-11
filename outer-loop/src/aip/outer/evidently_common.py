"""Evidently report identity, trust checks and metric lookup shared by gate and compare."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from .evidently_backend import EvidentlyReport, MetricResult, numeric

JOB_ROOT_TAG = "aip.job.root"
JOB_NODE_TAG = "aip.job.node"
OBSERVED_AT_TAG = "aip.observed_at"
SAMPLE_COUNT_TAG = "sample_count"
DEFAULT_SERIES = "default"
SERIES_LABEL = "regression_name"


class EvidenceSource(str, Enum):
    mlflow = "mlflow"
    evidently = "evidently"


@dataclass(frozen=True)
class Reason:
    code: str
    message: str


def parse_expected_tags(text: str | None) -> dict[str, str]:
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


def _as_utc(moment: datetime) -> datetime:
    # Evidently stores naive publisher-local timestamps; Azure ML jobs run in UTC.
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def newest_first(reports: list[EvidentlyReport]) -> list[EvidentlyReport]:
    """Return the reports sorted by timestamp, newest first; reports without one sort last."""
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(reports, key=lambda r: _as_utc(r.timestamp) if r.timestamp else epoch, reverse=True)


def sample_count(report: EvidentlyReport, metrics: list[MetricResult]) -> float | None:
    if SAMPLE_COUNT_TAG in report.metadata:
        return numeric(report.metadata[SAMPLE_COUNT_TAG])
    row_counts = [m for m in metrics if m.name == "RowCount" and not m.params]
    return numeric(row_counts[0].value) if len(row_counts) == 1 else None


def check_sample_count(
    report: EvidentlyReport, metrics: list[MetricResult], min_sample_count: int | None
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
    min_sample_count: int | None,
    now: datetime | None = None,
) -> list[Reason]:
    """Return reasons why the report cannot be trusted."""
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


def find_value(
    metrics: list[MetricResult],
    metric: str,
    series: str,
    *,
    labels: dict[str, str] | None = None,
    value_key: str | None = None,
) -> tuple[float, None] | tuple[None, str]:
    """Return (value, None) or (None, problem) where problem is missing|ambiguous|invalid."""
    matches = [m for m in metrics if m.name == metric]
    if labels:
        matches = [m for m in matches if all(str(m.params.get(k)) == v for k, v in labels.items())]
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
        key = value_key or ("mean" if "mean" in raw else None)
        if key is None or key not in raw:
            return None, "ambiguous"
        raw = raw[key]
    value = numeric(raw)
    return (value, None) if value is not None else (None, "invalid")
