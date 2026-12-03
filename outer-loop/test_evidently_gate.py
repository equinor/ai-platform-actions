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
from aip.outer.evidently_backend import EvidentlyClient, parse_metrics, parse_tests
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


def _perf_report() -> tuple[eg.EvidentlyReport, list]:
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

    @pytest.mark.parametrize("raw, message", [
        ({"metrics": {"MAE": {"max": 1}}, "segments": {}}, "unsupported thresholds key"),
        ({"MeanError": {"beat": "persistence"}}, "direction"),
        ({"MAE": {"max_regression": {"series": "production"}}}, "exactly one of relative or absolute"),
        ({"MAE": {}}, "at least one of"),
    ])
    def test_invalid_configs_are_rejected(self, raw, message):
        with pytest.raises(ValueError, match=message):
            eg.load_gate_config(raw)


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

    def test_missing_series_is_insufficient_unless_skipped(self):
        _, metrics = _perf_report()
        metrics = [m for m in metrics if m.params.get("regression_name") != "production"]
        strict = dict(PROMOTION_GATE, on_missing_series={})
        _, _, insufficient = eg.evaluate_thresholds(metrics, eg.load_gate_config(strict))
        assert [r.code for r in insufficient] == ["missing_series:MAE:production", "missing_series:RMSE:production"]

        checks, failures, insufficient = eg.evaluate_thresholds(metrics, eg.load_gate_config(PROMOTION_GATE))
        assert (failures, insufficient) == ([], [])
        assert sum(c.status == "SKIPPED" for c in checks) == 2

    def test_dict_values_need_an_explicit_value_key_without_mean(self):
        metrics = parse_metrics(_load("snapshot-demo-data-quality.json"))
        rule = {"metric": "MissingValueCount", "labels": {"column": "oil"}, "max": 0.01}
        _, _, insufficient = eg.evaluate_thresholds(metrics, eg.load_gate_config({"oil_missing": rule}))
        assert [r.code for r in insufficient] == ["ambiguous_metric:oil_missing"]

        _, failures, _ = eg.evaluate_thresholds(
            metrics, eg.load_gate_config({"oil_missing": {**rule, "value": "share"}})
        )
        assert [f.code for f in failures] == ["above_max:oil_missing"]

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
        parsed = _client_with(reports + [newer], {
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
        ok = eg.validate_evidence(
            report, metrics,
            expected_tags={"aip.model.name": "demo-model"},
            max_age=timedelta(days=1), min_sample_count=120, now=NOW,
        )
        assert ok == []

        issues = eg.validate_evidence(
            report, metrics,
            expected_tags={"aip.model.name": "other", "aip.data.current": "x"},
            max_age=timedelta(hours=1), min_sample_count=121, now=NOW,
        )
        assert [i.code for i in issues] == [
            "tag_mismatch:aip.model.name", "tag_mismatch:aip.data.current",
            "stale_evidence", "insufficient_samples",
        ]

    def test_expected_tags_parsing(self):
        assert eg.parse_expected_tags("\n a=1 \nb = x=y\n") == {"a": "1", "b": "x=y"}
        with pytest.raises(ValueError):
            eg.parse_expected_tags("no-separator")


class TestEvidentlyGateCli:
    @staticmethod
    def _run(args: list[str], tmp_path: Path, reports=None, thresholds=PROMOTION_GATE):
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
            result = runner.invoke(outer_app, base + args)
        outputs = output_file.read_text(encoding="utf-8") if output_file.exists() else ""
        return result, outputs, client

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
         "--max-evidence-age-minutes", "60"],
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--report-tag", "x", "--gate-on", "tests"],  # gateway URL without a token
        ["--evidence-source", "evidently", "--evidently-url", "http://evidently.example.com",
         "--evidently-project", PROJECT, "--evidently-token", TOKEN, "--report-tag", "x", "--gate-on", "tests"],
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN, "--report-tag", "x", "--gate-on", "tests", "--token", "arm"],
    ])
    def test_invalid_input_combinations_are_usage_errors(self, args):
        result = runner.invoke(outer_app, ["evaluate", "gate", *args])
        assert result.exit_code == 2
        assert TOKEN not in result.output
