"""
Evidently-backed candidate selection for ``compare candidates``.

Pure functions over parsed Evidently reports, so they can be tested against recorded
snapshots. Each published report is one candidate, identified by its ``aip.job.root``
metadata (or by its report ID when that tag is absent).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .evidently_backend import EvidentlyReport, MetricResult
from .evidently_gate import (
    DEFAULT_SERIES,
    JOB_NODE_TAG,
    JOB_ROOT_TAG,
    Reason,
    Rule,
    find_value,
    newest_first,
)

MAX_CANDIDATES = 100
DIRECTIONS = {"maximize", "minimize"}
RANKING_KEYS = {"primary", "direction", "directions", "weights", "series", "min_sample_count"}
EVIDENTLY_ONLY_RANKING_KEYS = {"series", "min_sample_count"}


@dataclass(frozen=True)
class RankingConfig:
    weights: dict[str, float]
    direction: str = "maximize"
    primary: str = ""
    directions: dict[str, str] = field(default_factory=dict)
    series: str = DEFAULT_SERIES
    min_sample_count: Optional[int] = None

    @property
    def metric_names(self) -> list[str]:
        names = list(self.weights)
        if self.primary and self.primary not in self.weights:
            names.insert(0, self.primary)
        return names


def load_ranking_config(raw: Any) -> RankingConfig:
    """Parse and strictly validate a ranking criteria file for the Evidently source."""
    if not isinstance(raw, dict) or not raw:
        raise ValueError("ranking criteria must be a non-empty mapping")
    unknown = sorted(set(raw) - RANKING_KEYS)
    if unknown:
        raise ValueError(f"unsupported ranking key(s): {', '.join(unknown)}")

    direction = raw.get("direction", "maximize")
    if direction not in DIRECTIONS:
        raise ValueError("direction must be maximize or minimize")
    directions = raw.get("directions") or {}
    if not isinstance(directions, dict) or any(v not in DIRECTIONS for v in directions.values()):
        raise ValueError("directions values must be maximize or minimize")

    weights = raw.get("weights") or {}
    if not isinstance(weights, dict):
        raise ValueError("weights must be a mapping")
    for name, weight in weights.items():
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight < 0:
            raise ValueError(f"weight for {name!r} must be a non-negative number")
    primary = str(raw.get("primary") or "")
    if not weights and not primary:
        raise ValueError("ranking criteria need weights or a primary metric")
    if not weights:
        weights = {primary: 1.0}

    min_samples = raw.get("min_sample_count")
    if min_samples is not None and (
        isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1
    ):
        raise ValueError("min_sample_count must be a positive integer")

    return RankingConfig(
        weights={str(k): float(v) for k, v in weights.items()},
        direction=direction,
        primary=primary,
        directions={str(k): str(v) for k, v in directions.items()},
        series=str(raw.get("series", DEFAULT_SERIES)),
        min_sample_count=min_samples,
    )


def candidate_id(report: EvidentlyReport) -> str:
    return report.metadata.get(JOB_ROOT_TAG) or report.id


def select_candidates(
    reports: list[EvidentlyReport],
    *,
    report_tag: Optional[str],
    run_ids: Optional[list[str]],
    child_run_name: Optional[str],
    limit: int = MAX_CANDIDATES,
) -> tuple[list[EvidentlyReport], list[tuple[str, Reason]], bool]:
    """Return (candidates newest first, unmatched run-id reasons, truncated).

    Only the newest matching report per ``aip.job.root`` is kept, so a re-published
    evaluation of the same job does not compete with itself.
    """
    wanted = set(run_ids or ())
    matches = newest_first([
        report for report in reports
        if (not report_tag or report_tag in report.tags)
        and (not wanted or report.metadata.get(JOB_ROOT_TAG) in wanted)
        and (not child_run_name or report.metadata.get(JOB_NODE_TAG) == child_run_name)
    ])
    seen: set[str] = set()
    candidates = []
    for report in matches:
        key = candidate_id(report)
        if key not in seen:
            seen.add(key)
            candidates.append(report)

    unmatched = [
        (run_id, Reason("no_report", f"no Evidently report matches job {run_id!r}"))
        for run_id in (run_ids or ()) if run_id not in seen
    ]
    return candidates[:limit], unmatched, len(candidates) > limit


def extract_metrics(
    metrics: list[MetricResult], config: RankingConfig
) -> tuple[dict[str, float], list[Reason]]:
    """Return the ranking metric values of one report, or the reasons they are unusable.

    A missing, ambiguous or non-numeric metric excludes the candidate rather than
    counting as 0, which could otherwise let incomplete evidence win.
    """
    values: dict[str, float] = {}
    reasons: list[Reason] = []
    for name in config.metric_names:
        rule = Rule(key=name, metric=name, series=config.series)
        value, problem = find_value(metrics, rule, config.series)
        if problem:
            code = "missing_metric" if problem == "missing" else f"{problem}_metric"
            reasons.append(Reason(
                f"{code}:{name}",
                f"{name} (series {config.series!r}) is {problem} in the report",
            ))
        else:
            values[name] = value
    return values, reasons
