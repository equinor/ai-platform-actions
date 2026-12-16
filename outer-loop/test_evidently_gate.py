"""Tests for evaluate gate with --evidence-source evidently.

Fixtures under testdata/evidently/ are responses recorded from an Evidently 0.7.23 UI
service: ``GET /api/projects/{id}/reports`` and ``.../{report}/download?report_format=json``.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from aip.outer import evidently_gate as eg
from aip.outer.evidently_backend import EvidentlyClient, EvidentlyReport, MetricResult, parse_metrics, parse_tests
from aip.outer.evidently_common import DEFAULT_SERIES, check_sample_count, parse_expected_tags, sample_count, validate_evidence
from aip.outer.main import app as outer_app

DATA = Path(__file__).parent / "testdata" / "evidently"
PROJECT = "01a23b2d-ee4c-7e8a-b2c2-0f3c5e3a1f00"
URL = "https://evidently.example.com/gateway"
TOKEN = "header.payload.signature-never-print"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

runner = CliRunner()


def _load(name: str):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def _reports_payload(observed_at: datetime | None = None) -> list[dict]:
    reports = _load("reports.json")
    if observed_at is not None:
        for report in reports:
            report["metadata"]["aip.observed_at"] = observed_at.isoformat()
    return reports


def _client_with(reports: list[dict], snapshots: dict[str, dict] | None = None) -> EvidentlyClient:
    snapshots = snapshots or {
        "demo-performance": _load("snapshot-demo-performance.json"),
        "demo-data-quality": _load("snapshot-demo-data-quality.json"),
    }
    by_id = {r["id"]: snapshots[r["tags"][0]] for r in reports}
    client = EvidentlyClient(URL, PROJECT, TOKEN)

    def fake_get(url, headers=None, params=None, timeout=None):
        response = MagicMock(ok=True, status_code=200)
        if url.endswith("/reports"):
            response.json.return_value = reports
        else:
            response.json.return_value = by_id[url.split("/")[-2]]
        return response

    client._session = MagicMock()
    client._session.get.side_effect = fake_get
    return client


def _perf_report() -> tuple[EvidentlyReport, list]:
    client = _client_with(_reports_payload())
    report = eg.select_report(client.list_reports(), report_tag="demo-performance", run_id=None, child_run_name=None)
    return report, parse_metrics(client.get_snapshot(report.id))


PROMOTION_GATE = {
    "version": "demo-promotion-v2",
    "min_sample_count": 100,
    "on_missing_series": {"production": "skip"},
    "metrics": {
        "MAE": {"beat": "persistence", "max_regression": {"series": "production", "relative": 0.02}},
        "RMSE": {"max_regression": {"series": "production", "relative": 0.02}},
    },
}


class TestGateConfig:
    def test_flat_v1_format_is_accepted(self):
        config = eg.load_gate_config({"R2Score": {"min": 0.9}, "RMSE": {"max": 3}})
        assert [(r.metric, r.min, r.max) for r in config.rules] == [("R2Score", 0.9, None), ("RMSE", None, 3.0)]

    def test_max_regression_zero_bounds_are_accepted(self):
        config = eg.load_gate_config({
            "MAE": {"max_regression": {"series": "production", "relative": 0}},
            "RMSE": {"max_regression": {"series": "production", "absolute": 0.0}},
        })
        assert [(r.metric, r.max_regression.relative, r.max_regression.absolute) for r in config.rules] == [
            ("MAE", 0.0, None),
            ("RMSE", None, 0.0),
        ]

    @pytest.mark.parametrize("raw, message", [
        (None, "non-empty mapping"),
        ({}, "non-empty mapping"),
        ([], "non-empty mapping"),
        ({"metrics": {}}, "metrics must be a non-empty mapping"),
        ({"metrics": {"MAE": {"max": 1}}, "segments": {}}, "unsupported thresholds key"),
        ({"MAE": "bad"}, "thresholds for 'MAE' must be a mapping"),
        ({"MAE": {"unknown": 1, "max": 1}}, "unsupported key"),
        ({"MAE": {"labels": "bad", "max": 1}}, "labels for 'MAE' must be a mapping"),
        ({"MAE": {"direction": "up", "max": 1}}, "direction for 'MAE' must be minimize or maximize"),
        ({"MeanError": {"beat": "persistence"}}, "direction"),
        ({"MAE": {"max_regression": {"series": "production"}}}, "exactly one of relative or absolute"),
        ({"MAE": {"max_regression": {"series": "production", "relative": 0.1, "absolute": 0.1}}}, "exactly one of relative or absolute"),
        ({"MAE": {"max_regression": {"relative": 0.1}}}, "needs a series"),
        ({"MAE": {"max_regression": {"series": "production", "relative": -0.01}}}, "must be non-negative"),
        ({"MAE": {"max_regression": {"series": "production", "absolute": -0.1}}}, "must be non-negative"),
        ({"MAE": {}}, "at least one of"),
        ({"MAE": {"min": True}}, "finite number"),
        ({"MAE": {"min": False}}, "finite number"),
        ({"MAE": {"max": True}}, "finite number"),
        ({"MAE": {"max": False}}, "finite number"),
        ({"MAE": {"min": float("nan")}}, "finite number"),
        ({"MAE": {"max": float("inf")}}, "finite number"),
        ({"MAE": {"min": float("-inf")}}, "finite number"),
        ({"MAE": {"max": 10**400}}, "finite number"),
        ({"MAE": {"max_regression": {"series": "production", "relative": float("nan")}}}, "finite number"),
        ({"MAE": {"max_regression": {"series": "production", "absolute": float("inf")}}}, "finite number"),
        ({"MAE": {"max_regression": {"series": "production", "relative": True}}}, "finite number"),
        ({"MAE": {"max_regression": {"series": "production", "absolute": False}}}, "finite number"),
        ({"metrics": {"MAE": {"max": 1}}, "min_sample_count": True}, "positive integer"),
        ({"metrics": {"MAE": {"max": 1}}, "min_sample_count": False}, "positive integer"),
        ({"metrics": {"MAE": {"max": 1}}, "min_sample_count": 0}, "positive integer"),
        ({"metrics": {"MAE": {"max": 1}}, "min_sample_count": 1.5}, "positive integer"),
        ({"metrics": {"MAE": {"max": 1}}, "on_missing_series": {"production": "fail"}}, "skip or insufficient-evidence"),
        ({"MAE": {"metric": "", "max": 1}}, "metric for 'MAE' must be a non-empty string"),
        ({"MAE": {"series": "  ", "max": 1}}, "series for 'MAE' must be a non-empty string"),
        ({"MAE": {"metric": 123, "max": 1}}, "metric for 'MAE' must be a non-empty string"),
        ({"MAE": {"series": 123, "max": 1}}, "series for 'MAE' must be a non-empty string"),
    ])
    def test_invalid_configs_are_rejected(self, raw, message):
        with pytest.raises(ValueError, match=message):
            eg.load_gate_config(raw)

    def test_null_metric_and_series_use_defaults(self):
        config = eg.load_gate_config({"MAE": {"metric": None, "series": None, "max": 3.0}})
        assert len(config.rules) == 1
        assert config.rules[0].metric == "MAE"
        assert config.rules[0].series == DEFAULT_SERIES


class TestRecordedSnapshots:
    def test_comparative_thresholds_pass_on_recorded_regression_report(self):
        _, metrics = _perf_report()
        checks, failures, insufficient = eg.evaluate_thresholds(metrics, eg.load_gate_config(PROMOTION_GATE))
        assert (failures, insufficient) == ([], [])
        assert {c.check for c in checks} == {"beat persistence", "max_regression production"}

    def test_failures_use_stable_reason_codes(self):
        _, metrics = _perf_report()
        config = eg.load_gate_config({"metrics": {
            "R2Score": {"min": 0.99},
            "MAE": {"max": 1.0},
            # Recorded candidate bias -0.104 vs production 0.0046.
            "MeanError": {"beat": "production", "direction": "maximize"},
        }})
        _, failures, insufficient = eg.evaluate_thresholds(metrics, config)
        assert insufficient == []
        assert [f.code for f in failures] == ["below_min:R2Score", "above_max:MAE", "not_better_than:MeanError:production"]

    def test_min_and_max_boundaries_are_inclusive(self):
        metrics = [MetricResult("MAE", "MAE", {"regression_name": "default"}, 2.0)]
        checks, failures, insufficient = eg.evaluate_thresholds(
            metrics, eg.load_gate_config({"MAE": {"min": 2.0, "max": 2.0}}),
        )
        assert (failures, insufficient) == ([], [])
        assert [c.status for c in checks] == ["PASS", "PASS"]

    @pytest.mark.parametrize("candidate, bound, expected_status", [
        (2.5, {"absolute": 0.5}, "PASS"),
        (2.51, {"absolute": 0.5}, "FAIL"),
        (2.1, {"relative": 0.05}, "PASS"),
        (2.11, {"relative": 0.05}, "FAIL"),
    ])
    def test_max_regression_minimize_absolute_and_relative_boundaries(self, candidate, bound, expected_status):
        metrics = [
            MetricResult("MAE", "MAE(default)", {"regression_name": "default"}, candidate),
            MetricResult("MAE", "MAE(production)", {"regression_name": "production"}, 2.0),
        ]
        config = eg.load_gate_config({"MAE": {"max_regression": {"series": "production", **bound}}})
        checks, failures, insufficient = eg.evaluate_thresholds(metrics, config)
        assert insufficient == []
        assert [c.status for c in checks] == [expected_status]
        assert [f.code for f in failures] == ([] if expected_status == "PASS" else ["regression_vs:MAE:production"])

    @pytest.mark.parametrize("metric, direction, baseline, candidate, bound, expected_status", [
        ("R2Score", None, 0.90, 0.855, {"relative": 0.05}, "PASS"),
        ("R2Score", None, 0.90, 0.854, {"relative": 0.05}, "FAIL"),
        ("R2Score", None, 0.90, 0.85, {"absolute": 0.05}, "PASS"),
        ("R2Score", None, 0.90, 0.849, {"absolute": 0.05}, "FAIL"),
        # Negative baseline still uses abs(baseline) * relative, allowing downward margin to -11.0.
        ("MeanError", "maximize", -10.0, -11.0, {"relative": 0.1}, "PASS"),
        ("MeanError", "maximize", -10.0, -11.1, {"relative": 0.1}, "FAIL"),
    ])
    def test_max_regression_maximize_boundary_and_failure(
        self, metric, direction, baseline, candidate, bound, expected_status,
    ):
        metrics = [
            MetricResult(metric, f"{metric}(default)", {"regression_name": "default"}, candidate),
            MetricResult(metric, f"{metric}(production)", {"regression_name": "production"}, baseline),
        ]
        rule = {"max_regression": {"series": "production", **bound}}
        if direction:
            rule["direction"] = direction
        checks, failures, insufficient = eg.evaluate_thresholds(metrics, eg.load_gate_config({metric: rule}))
        assert insufficient == []
        assert [c.status for c in checks] == [expected_status]
        assert [f.code for f in failures] == (
            [] if expected_status == "PASS" else [f"regression_vs:{metric}:production"]
        )

    @pytest.mark.parametrize("metric, candidate, baseline, expected_status", [
        ("MAE", 1.9, 2.0, "PASS"),
        ("MAE", 2.0, 2.0, "FAIL"),
        ("MAE", 2.1, 2.0, "FAIL"),
        ("R2Score", 0.95, 0.90, "PASS"),
        ("R2Score", 0.90, 0.90, "FAIL"),
        ("R2Score", 0.85, 0.90, "FAIL"),
    ])
    def test_beat_requires_strict_improvement_and_fails_on_equality(self, metric, candidate, baseline, expected_status):
        metrics = [
            MetricResult(metric, f"{metric}(default)", {"regression_name": "default"}, candidate),
            MetricResult(metric, f"{metric}(production)", {"regression_name": "production"}, baseline),
        ]
        checks, failures, insufficient = eg.evaluate_thresholds(
            metrics, eg.load_gate_config({metric: {"beat": "production"}}),
        )
        assert insufficient == []
        assert [c.status for c in checks] == [expected_status]
        assert [f.code for f in failures] == (
            [] if expected_status == "PASS" else [f"not_better_than:{metric}:production"]
        )

    def test_missing_series_is_insufficient_unless_skipped(self):
        _, metrics = _perf_report()
        metrics = [m for m in metrics if m.params.get("regression_name") != "production"]
        strict = dict(PROMOTION_GATE, on_missing_series={})
        _, _, insufficient = eg.evaluate_thresholds(metrics, eg.load_gate_config(strict))
        assert [r.code for r in insufficient] == ["missing_series:MAE:production", "missing_series:RMSE:production"]

        checks, failures, insufficient = eg.evaluate_thresholds(metrics, eg.load_gate_config(PROMOTION_GATE))
        assert (failures, insufficient) == ([], [])
        assert sum(c.status == "SKIPPED" for c in checks) == 2

    def test_non_default_series_is_missing_when_metric_has_no_series_param(self):
        unscoped = [MetricResult("MAE", "MAE", {}, 1.2)]
        config = eg.load_gate_config({"MAE": {"series": "production", "max": 2.0}})
        checks, failures, insufficient = eg.evaluate_thresholds(unscoped, config)
        assert failures == []
        assert [r.code for r in insufficient] == ["missing_metric:MAE"]
        assert [(c.status, c.actual) for c in checks] == [("MISSING", None)]

        scoped = [MetricResult("MAE", "MAE(production)", {"regression_name": "production"}, 1.2)]
        checks, failures, insufficient = eg.evaluate_thresholds(scoped, config)
        assert (failures, insufficient) == ([], [])
        assert [(c.status, c.actual) for c in checks] == [("PASS", 1.2)]

    def test_dict_values_need_an_explicit_value_key_without_mean(self):
        metrics = parse_metrics(_load("snapshot-demo-data-quality.json"))
        rule = {"metric": "MissingValueCount", "labels": {"column": "oil"}, "max": 0.01}
        _, _, insufficient = eg.evaluate_thresholds(metrics, eg.load_gate_config({"oil_missing": rule}))
        assert [r.code for r in insufficient] == ["ambiguous_metric:oil_missing"]

        _, _, insufficient_bad_key = eg.evaluate_thresholds(
            metrics, eg.load_gate_config({"oil_missing": {**rule, "value": "nonexistent"}}),
        )
        assert [r.code for r in insufficient_bad_key] == ["ambiguous_metric:oil_missing"]

        _, failures, _ = eg.evaluate_thresholds(
            metrics, eg.load_gate_config({"oil_missing": {**rule, "value": "share"}})
        )
        assert [f.code for f in failures] == ["above_max:oil_missing"]

    def test_duplicate_metrics_and_invalid_metric_values_are_insufficient_evidence(self):
        duplicate_metrics = [
            MetricResult("MissingValueCount", "MissingValueCount(column=oil)", {"column": "oil"}, {"share": 0.01}),
            MetricResult("MissingValueCount", "MissingValueCount(column=gas)", {"column": "gas"}, {"share": 0.02}),
        ]
        checks, failures, insufficient = eg.evaluate_thresholds(
            duplicate_metrics,
            eg.load_gate_config({"missing_any": {"metric": "MissingValueCount", "value": "share", "max": 0.05}}),
        )
        assert failures == []
        assert [r.code for r in insufficient] == ["ambiguous_metric:missing_any"]
        assert [(c.rule, c.status, c.actual) for c in checks] == [("missing_any", "MISSING", None)]

        invalid_metrics = [
            MetricResult("MAE", "MAE", {"regression_name": "default"}, {"mean": float("nan")}),
            MetricResult("RMSE", "RMSE", {"regression_name": "default"}, "not-a-number"),
            MetricResult("R2Score", "R2Score", {"regression_name": "default"}, True),
        ]
        checks, failures, insufficient = eg.evaluate_thresholds(
            invalid_metrics,
            eg.load_gate_config({
                "MAE": {"max": 3.0},
                "RMSE": {"max": 3.0},
                "R2Score": {"min": 0.5},
                "MissingMetric": {"max": 1.0},
            }),
        )
        assert failures == []
        assert [r.code for r in insufficient] == [
            "invalid_metric:MAE",
            "invalid_metric:RMSE",
            "invalid_metric:R2Score",
            "missing_metric:MissingMetric",
        ]
        assert all(c.status == "MISSING" and c.actual is None for c in checks)

    def test_test_outcomes_map_to_gate_results(self):
        snapshot = _load("snapshot-demo-data-quality.json")
        failures, warnings, insufficient = eg.evaluate_tests(parse_tests(snapshot))
        assert eg.decide(failures, warnings, insufficient) == "warning"
        assert [w.code for w in warnings] == ["test_warning:MissingValueCount(column=oil)"]

        snapshot["tests"][2]["status"] = "FAIL"
        snapshot["tests"][0]["status"] = "ERROR"
        failures, warnings, insufficient = eg.evaluate_tests(parse_tests(snapshot))
        assert eg.decide(failures, warnings, insufficient) == "insufficient-evidence"
        assert [f.code for f in failures] == ["test_fail:DuplicatedRowCount()"]

        assert eg.decide(*eg.evaluate_tests([])) == "insufficient-evidence"

    def test_unknown_or_only_skipped_test_statuses_fail_closed(self):
        snapshot = _load("snapshot-demo-data-quality.json")
        for test in snapshot["tests"]:
            test["status"] = "SKIPPED"
        _, _, insufficient = eg.evaluate_tests(parse_tests(snapshot))
        assert [r.code for r in insufficient] == ["no_tests"]

        snapshot["tests"][0]["status"] = "SUCCESS"
        del snapshot["tests"][1]["status"]
        failures, warnings, insufficient = eg.evaluate_tests(parse_tests(snapshot))
        assert eg.decide(failures, warnings, insufficient) == "insufficient-evidence"
        assert [r.code for r in insufficient] == ["test_unknown_status:MissingValueCount(column=oil)"]


class TestEvidence:
    def test_selection_uses_tag_job_root_and_node_and_prefers_newest(self):
        reports = _reports_payload()
        newer = copy.deepcopy(reports[0])
        newer["id"] = "01a23b2d-ffff-7000-8000-000000000001"
        newer["timestamp"] = "2026-12-04T00:00:00"
        newer["metadata"]["aip.job.root"] = "other_pipeline"
        timeless = copy.deepcopy(reports[0])
        timeless["id"] = "01a23b2d-ffff-7000-8000-000000000002"
        timeless["timestamp"] = None
        parsed = _client_with([timeless] + reports + [newer], {
            "demo-performance": {}, "demo-data-quality": {},
        }).list_reports()

        latest = eg.select_report(parsed, report_tag="demo-performance", run_id=None, child_run_name=None)
        by_job = eg.select_report(parsed, report_tag="demo-performance", run_id="quiet_pipeline_123", child_run_name="performance")
        wrong_node = eg.select_report(parsed, report_tag=None, run_id="quiet_pipeline_123", child_run_name="quality")
        assert latest.id == newer["id"]
        assert by_job.id == reports[0]["id"]
        assert wrong_node is None

    def test_identity_freshness_and_sample_count_fail_closed(self):
        report, metrics = _perf_report()
        ok = validate_evidence(
            report, metrics,
            expected_tags={"aip.model.name": "demo-model"},
            max_age=timedelta(days=1), min_sample_count=120, now=NOW,
        )
        assert ok == []

        issues = validate_evidence(
            report, metrics,
            expected_tags={"aip.model.name": "other", "aip.data.current": "x"},
            max_age=timedelta(hours=1), min_sample_count=121, now=NOW,
        )
        assert [i.code for i in issues] == [
            "tag_mismatch:aip.model.name", "tag_mismatch:aip.data.current",
            "stale_evidence", "insufficient_samples",
        ]

    def test_observed_at_fallback_naive_malformed_and_future(self):
        fresh_ts = NOW.replace(tzinfo=None) - timedelta(minutes=30)
        stale_ts = NOW.replace(tzinfo=None) - timedelta(hours=3)

        # Fallback to naive report.timestamp (treated as UTC) when aip.observed_at is absent.
        fresh_fallback = EvidentlyReport("r1", fresh_ts, (), {})
        assert validate_evidence(
            fresh_fallback, [], expected_tags={}, max_age=timedelta(hours=1), min_sample_count=None, now=NOW,
        ) == []

        stale_fallback = EvidentlyReport("r2", stale_ts, (), {})
        issues = validate_evidence(
            stale_fallback, [], expected_tags={}, max_age=timedelta(hours=1), min_sample_count=None, now=NOW,
        )
        assert [i.code for i in issues] == ["stale_evidence"]

        # Neither aip.observed_at nor report.timestamp -> missing_timestamp.
        no_time = EvidentlyReport("r3", None, (), {})
        issues = validate_evidence(
            no_time, [], expected_tags={}, max_age=timedelta(hours=1), min_sample_count=None, now=NOW,
        )
        assert [i.code for i in issues] == ["missing_timestamp"]

        # Naive or malformed aip.observed_at -> invalid_observed_at.
        for bad_observed_at in ("2026-12-01T11:30:00", "not-a-timestamp"):
            bad = EvidentlyReport("r4", fresh_ts, (), {"aip.observed_at": bad_observed_at})
            issues = validate_evidence(
                bad, [], expected_tags={}, max_age=timedelta(hours=1), min_sample_count=None, now=NOW,
            )
            assert [i.code for i in issues] == ["invalid_observed_at"]

        # Z suffix is accepted as UTC.
        z_suffix = EvidentlyReport("r5", None, (), {"aip.observed_at": "2026-12-01T11:30:00Z"})
        assert validate_evidence(
            z_suffix, [], expected_tags={}, max_age=timedelta(hours=1), min_sample_count=None, now=NOW,
        ) == []

        # Within 5-minute clock-skew allowance passes; beyond 5 minutes fails as future_evidence.
        within_skew = EvidentlyReport("r6", None, (), {"aip.observed_at": (NOW + timedelta(minutes=5)).isoformat()})
        assert validate_evidence(
            within_skew, [], expected_tags={}, max_age=timedelta(hours=1), min_sample_count=None, now=NOW,
        ) == []

        in_future = EvidentlyReport("r7", None, (), {"aip.observed_at": (NOW + timedelta(minutes=6)).isoformat()})
        issues = validate_evidence(
            in_future, [], expected_tags={}, max_age=timedelta(hours=1), min_sample_count=None, now=NOW,
        )
        assert [i.code for i in issues] == ["future_evidence"]

    def test_sample_count_falls_back_to_row_count_and_fails_closed(self):
        report, metrics = _perf_report()
        no_meta = EvidentlyReport(
            report.id,
            report.timestamp,
            report.tags,
            {k: v for k, v in report.metadata.items() if k != "sample_count"},
        )
        assert sample_count(no_meta, metrics) == 120.0
        assert check_sample_count(no_meta, metrics, 120) == []
        assert [r.code for r in check_sample_count(no_meta, metrics, 121)] == ["insufficient_samples"]

        # Neither metadata nor unparameterized RowCount -> missing_sample_count.
        no_row_count = [m for m in metrics if m.name != "RowCount"]
        assert [r.code for r in check_sample_count(no_meta, no_row_count, 10)] == ["missing_sample_count"]

        # Parameterized or duplicated RowCount metrics are ignored rather than guessed.
        parameterized = [MetricResult("RowCount", "RowCount(column=oil)", {"column": "oil"}, 120.0)]
        assert [r.code for r in check_sample_count(no_meta, parameterized, 10)] == ["missing_sample_count"]
        duplicated = [MetricResult("RowCount", "RowCount()", {}, 120.0), MetricResult("RowCount", "RowCount()", {}, 120.0)]
        assert [r.code for r in check_sample_count(no_meta, duplicated, 10)] == ["missing_sample_count"]

        # Present but non-numeric sample_count metadata fails closed instead of falling back to RowCount.
        bad_meta = EvidentlyReport(report.id, report.timestamp, report.tags, {**report.metadata, "sample_count": "many"})
        assert sample_count(bad_meta, metrics) is None
        assert [r.code for r in check_sample_count(bad_meta, metrics, 10)] == ["missing_sample_count"]

    def test_expected_tags_parsing_and_duplicate_rejection(self):
        assert parse_expected_tags(None) == {}
        assert parse_expected_tags("\n a=1 \nb = x=y\n") == {"a": "1", "b": "x=y"}
        with pytest.raises(ValueError, match="key=value"):
            parse_expected_tags("no-separator")
        with pytest.raises(ValueError, match="key=value"):
            parse_expected_tags("=value")
        with pytest.raises(ValueError, match="repeats key 'a'"):
            parse_expected_tags("a=1\na=2")

    def test_validate_evidence_normalizes_naive_now_as_utc(self):
        report, metrics = _perf_report()
        naive_now = NOW.replace(tzinfo=None)
        issues = validate_evidence(
            report, metrics,
            expected_tags={"aip.model.name": "demo-model"},
            max_age=timedelta(days=1), min_sample_count=120, now=naive_now,
        )
        assert issues == []


class TestEvidentlyGateCli:
    @staticmethod
    def _run(args: list[str], tmp_path: Path, reports=None, thresholds=PROMOTION_GATE, cli=runner):
        output_file = tmp_path / "out.txt"
        thresholds_path = tmp_path / "gate.yaml"
        thresholds_path.write_text(json.dumps(thresholds))
        reports = reports if reports is not None else _reports_payload(datetime.now(timezone.utc) - timedelta(hours=1))
        client = _client_with(reports)
        base = [
            "evaluate", "gate", "--evidence-source", "evidently",
            "--evidently-url", URL, "--evidently-project", PROJECT, "--evidently-token", TOKEN,
        ]
        args = [str(thresholds_path) if a == "THRESHOLDS" else a for a in args]
        with patch("aip.outer.evaluate.EvidentlyClient", return_value=client), \
             patch.dict("os.environ", {"GITHUB_OUTPUT": str(output_file), "GITHUB_STEP_SUMMARY": str(tmp_path / "s.md")}):
            result = cli.invoke(outer_app, base + args)
        outputs = output_file.read_text(encoding="utf-8") if output_file.exists() else ""
        return result, outputs, client

    @pytest.mark.parametrize("extra, code, reason", [
        ([], 1, "below_min:R2Score"),
        (["--run-id", "unknown_job"], 2, "no_report"),
    ])
    def test_json_preserves_rejected_decision_without_github_writes(self, tmp_path, extra, code, reason):
        for name in ("out.txt", "s.md"):
            (tmp_path / name).write_bytes(b"unchanged")
        result, outputs, _ = self._run(
            ["--report-tag", "demo-performance", "--thresholds-file", "THRESHOLDS",
             *extra, "--output", "json"],
            tmp_path, thresholds={"R2Score": {"min": 0.99}}, cli=CliRunner(mix_stderr=False),
        )
        assert result.exit_code == code, result.output
        decision = json.loads(result.stdout)
        assert json.loads(decision["reasons"]) == [reason]
        assert "\n" in decision["summary"]
        assert "Overall result" in result.stderr
        assert outputs == "unchanged"
        assert (tmp_path / "s.md").read_bytes() == b"unchanged"

    def test_pass_writes_outputs_and_sends_bearer_token(self, tmp_path):
        result, outputs, client = self._run(
            ["--report-tag", "demo-performance", "--run-id", "quiet_pipeline_123",
             "--child-run-name", "performance", "--thresholds-file", "THRESHOLDS",
             "--expected-tags", "aip.model.name=demo-model"],
            tmp_path,
        )
        assert result.exit_code == 0, result.output
        assert "result=pass" in outputs
        assert f"report-url={URL}/projects/{PROJECT}/reports/" in outputs
        assert 'reasons=[]' in outputs
        assert '"aip.model.version": "7"' in outputs
        headers = client._session.get.call_args_list[0].kwargs["headers"]
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        assert TOKEN not in result.output

    @pytest.mark.parametrize("fail_on, exit_code", [("fail", 1), ("error", 0)])
    def test_fail_on_controls_exit_code_for_rejections(self, tmp_path, fail_on, exit_code):
        result, outputs, _ = self._run(
            ["--report-tag", "demo-performance", "--thresholds-file", "THRESHOLDS", "--fail-on", fail_on],
            tmp_path, thresholds={"R2Score": {"min": 0.99}},
        )
        assert result.exit_code == exit_code, result.output
        assert "result=fail" in outputs
        assert 'reasons=["below_min:R2Score"]' in outputs

    def test_missing_or_stale_evidence_exits_2_even_with_fail_on_error(self, tmp_path):
        result, outputs, _ = self._run(
            ["--report-tag", "demo-performance", "--run-id", "unknown_job",
             "--thresholds-file", "THRESHOLDS", "--fail-on", "error"],
            tmp_path,
        )
        assert result.exit_code == 2
        assert 'reasons=["no_report"]' in outputs

        result, outputs, _ = self._run(
            ["--report-tag", "demo-performance", "--thresholds-file", "THRESHOLDS"],
            tmp_path, reports=_reports_payload(datetime.now(timezone.utc) - timedelta(days=2)),
        )
        assert result.exit_code == 2
        assert "result=insufficient-evidence" in outputs
        assert "stale_evidence" in outputs

    def test_gate_on_tests_returns_warning_and_passes(self, tmp_path):
        result, outputs, _ = self._run(["--report-tag", "demo-data-quality", "--gate-on", "tests"], tmp_path)
        assert result.exit_code == 0, result.output
        assert "result=warning" in outputs

    def test_unauthorized_token_is_insufficient_evidence_without_echoing_it(self, tmp_path):
        client = EvidentlyClient(URL, PROJECT, TOKEN)
        client._session = MagicMock()
        client._session.get.return_value = MagicMock(ok=False, status_code=401)
        with patch("aip.outer.evaluate.EvidentlyClient", return_value=client), \
             patch.dict("os.environ", {"GITHUB_OUTPUT": str(tmp_path / "o"), "GITHUB_STEP_SUMMARY": str(tmp_path / "s")}):
            result = runner.invoke(outer_app, [
                "evaluate", "gate", "--evidence-source", "evidently", "--evidently-url", URL,
                "--evidently-project", PROJECT, "--evidently-token", TOKEN,
                "--report-tag", "x", "--gate-on", "tests",
            ])
        assert result.exit_code == 2
        assert "evidently_unauthorized" in (tmp_path / "o").read_text()
        assert TOKEN not in result.output

    @pytest.mark.parametrize("args", [
        # Evidently inputs are rejected for the MLflow source rather than ignored.
        ["--mlflow-url", "https://m", "--experiment-name", "e", "--thresholds-file", "t", "--report-tag", "x"],
        ["--mlflow-url", "https://m", "--experiment-name", "e", "--thresholds-file", "t",
         "--max-evidence-age-minutes", "1440"],  # explicitly setting even the default is Evidently-only
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--report-tag", "x", "--gate-on", "tests"],  # gateway URL without a token
        ["--evidence-source", "evidently", "--evidently-url", "http://evidently.example.com",
         "--evidently-project", PROJECT, "--evidently-token", TOKEN, "--report-tag", "x", "--gate-on", "tests"],
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN, "--report-tag", "x", "--gate-on", "tests", "--token", "arm"],
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN, "--child-run-name", "performance", "--gate-on", "tests"],  # neither report-tag nor run-id
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN, "--report-tag", "x", "--gate-on", "thresholds"],  # missing thresholds-file
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN, "--report-tag", "x", "--gate-on", "tests", "--thresholds-file", "t.yaml"],
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN, "--report-tag", "x", "--gate-on", "tests", "--expected-tags", "a=1\na=2"],
        ["--gate-on", "tests"],
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-token", TOKEN,
         "--report-tag", "x", "--gate-on", "tests"],  # missing evidently-project
    ])
    def test_invalid_input_combinations_are_usage_errors(self, args):
        result = runner.invoke(outer_app, ["evaluate", "gate", *args])
        assert result.exit_code == 2
        assert TOKEN not in result.output

    def test_invalid_thresholds_file_is_usage_error(self, tmp_path):
        result, _, _ = self._run(
            ["--report-tag", "demo-performance", "--thresholds-file", "THRESHOLDS"],
            tmp_path, thresholds={"MAE": {"min": True}},
        )
        assert result.exit_code == 2

    def test_in_cluster_url_succeeds_without_token(self, tmp_path):
        output_file = tmp_path / "out.txt"
        thresholds_path = tmp_path / "gate.yaml"
        thresholds_path.write_text(json.dumps(PROMOTION_GATE))
        in_cluster_url = "http://evidently.monitoring.svc.cluster.local:8000"
        reports = _reports_payload(datetime.now(timezone.utc) - timedelta(hours=1))
        client = _client_with(reports)
        client._base_url = in_cluster_url
        client._token = None
        with patch("aip.outer.evaluate.EvidentlyClient", return_value=client) as client_cls, \
             patch.dict("os.environ", {"GITHUB_OUTPUT": str(output_file), "GITHUB_STEP_SUMMARY": str(tmp_path / "s.md")}):
            result = runner.invoke(outer_app, [
                "evaluate", "gate", "--evidence-source", "evidently",
                "--evidently-url", in_cluster_url, "--evidently-project", PROJECT,
                "--report-tag", "demo-performance", "--thresholds-file", str(thresholds_path),
            ])
        assert result.exit_code == 0, result.output
        assert "result=pass" in output_file.read_text(encoding="utf-8")
        client_cls.assert_called_once_with(in_cluster_url, PROJECT, None)

    def test_child_run_name_without_run_id_is_allowed_with_report_tag(self, tmp_path):
        result, outputs, _ = self._run(
            ["--report-tag", "demo-performance", "--child-run-name", "performance",
             "--thresholds-file", "THRESHOLDS"],
            tmp_path,
        )
        assert result.exit_code == 0, result.output
        assert "result=pass" in outputs
        summary = (tmp_path / "s.md").read_text(encoding="utf-8")
        assert "**Node:** `performance`" in summary

