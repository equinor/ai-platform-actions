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

from aip.outer import evidently_compare as ec
from aip.outer import evidently_gate as eg
from aip.outer.evidently_backend import EvidentlyClient, EvidentlyReport, parse_metrics, parse_tests
from aip.outer.evidently_common import DEFAULT_SERIES, parse_expected_tags, validate_evidence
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

    @pytest.mark.parametrize("raw, message", [
        ({"metrics": {"MAE": {"max": 1}}, "segments": {}}, "unsupported thresholds key"),
        ({"MeanError": {"beat": "persistence"}}, "direction"),
        ({"MAE": {"max_regression": {"series": "production"}}}, "exactly one of relative or absolute"),
        ({"MAE": {}}, "at least one of"),
        ({"MAE": {"min": float("nan")}}, "finite number"),
        ({"MAE": {"max": float("inf")}}, "finite number"),
        ({"MAE": {"min": float("-inf")}}, "finite number"),
        ({"MAE": {"max_regression": {"series": "production", "relative": float("nan")}}}, "finite number"),
        ({"MAE": {"max_regression": {"series": "production", "absolute": float("inf")}}}, "finite number"),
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

    def test_expected_tags_parsing(self):
        assert parse_expected_tags("\n a=1 \nb = x=y\n") == {"a": "1", "b": "x=y"}
        with pytest.raises(ValueError):
            parse_expected_tags("no-separator")

    def test_list_reports_omits_none_metadata_values(self):
        reports = _reports_payload()
        reports[0]["metadata"].update({
            "aip.job.root": None,
            "sample_count": None,
            "zero": 0,
        })
        parsed = _client_with(reports, {"demo-performance": {}, "demo-data-quality": {}}).list_reports()
        meta = parsed[0].metadata
        assert "aip.job.root" not in meta
        assert "sample_count" not in meta
        assert meta["zero"] == "0"
        assert ec.candidate_id(parsed[0]) == parsed[0].id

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
         "--max-evidence-age-minutes", "1440"],  # explicitly setting even the default is Evidently-only
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--report-tag", "x", "--gate-on", "tests"],  # gateway URL without a token
        ["--evidence-source", "evidently", "--evidently-url", "http://evidently.example.com",
         "--evidently-project", PROJECT, "--evidently-token", TOKEN, "--report-tag", "x", "--gate-on", "tests"],
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN, "--report-tag", "x", "--gate-on", "tests", "--token", "arm"],
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN, "--child-run-name", "performance", "--gate-on", "tests"],  # neither report-tag nor run-id
    ])
    def test_invalid_input_combinations_are_usage_errors(self, args):
        result = runner.invoke(outer_app, ["evaluate", "gate", *args])
        assert result.exit_code == 2
        assert TOKEN not in result.output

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


# ---------------------------------------------------------------------------
# compare candidates --evidence-source evidently
# ---------------------------------------------------------------------------

RANKING = {"primary": "MAE", "direction": "minimize", "weights": {"MAE": 0.7, "RMSE": 0.3}, "min_sample_count": 100}


def _report_id(n: int) -> str:
    return f"01a23b2d-0000-7000-8000-{n:012d}"


def _candidate(n: int, job: str, *, hours_ago: float | None = None, **metadata) -> dict:
    """A copy of the recorded performance report; by default lower ``n`` is newer."""
    report = copy.deepcopy(_load("reports.json")[0])
    observed = datetime.now(timezone.utc) - timedelta(hours=hours_ago if hours_ago is not None else 1 + n / 100)
    report.update(id=_report_id(n), timestamp=observed.replace(tzinfo=None).isoformat())
    report["metadata"].update({"aip.job.root": job, "aip.observed_at": observed.isoformat(), **metadata})
    return report


def _perf_snapshot(mae: float | None = None) -> dict:
    """The recorded regression snapshot; ``mae`` overrides the candidate MAE, ``-1`` drops it."""
    snapshot = _load("snapshot-demo-performance.json")
    for item in list(snapshot["metrics"]):
        config = item["config"]
        if config["type"].endswith(":MAE") and config.get("regression_name") == "default":
            if mae == -1:
                snapshot["metrics"].remove(item)
            elif mae is not None:
                item["value"]["mean"] = mae
    return snapshot


def _compare_client(reports: list[dict], snapshots: dict[str, dict]) -> EvidentlyClient:
    client = EvidentlyClient(URL, PROJECT, TOKEN)

    def fake_get(url, headers=None, params=None, timeout=None):
        response = MagicMock(ok=True, status_code=200)
        response.json.return_value = reports if url.endswith("/reports") else snapshots[url.split("/")[-2]]
        return response

    client._session = MagicMock()
    client._session.get.side_effect = fake_get
    return client


def _parsed(reports: list[dict]) -> list[EvidentlyReport]:
    return _compare_client(reports, {}).list_reports()


class TestEvidentlyCompare:
    def test_selection_keeps_newest_report_per_job_and_reports_unmatched_run_ids(self):
        reports = _parsed([
            _candidate(1, "job-a", hours_ago=1),
            _candidate(2, "job-a", hours_ago=5),
            _candidate(3, "job-b", hours_ago=2),
            _candidate(4, "job-c", hours_ago=3, **{"aip.job.node": "other"}),
        ])
        selected, unmatched, truncated = ec.select_candidates(
            reports, report_tag="demo-performance", run_ids=None, child_run_name="performance",
        )
        assert [r.id for r in selected] == [_report_id(1), _report_id(3)]
        assert (unmatched, truncated) == ([], False)

        selected, unmatched, _ = ec.select_candidates(
            reports, report_tag=None, run_ids=["job-b", "job-x", "job-x", "job-b"], child_run_name=None,
        )
        assert [r.id for r in selected] == [_report_id(3)]
        assert [(job, r.code) for job, r in unmatched] == [("job-x", "no_report")]

        _, _, truncated = ec.select_candidates(reports, report_tag=None, run_ids=None, child_run_name=None, limit=2)
        assert truncated

    def test_missing_ranking_metric_is_a_reason_not_zero(self):
        config = ec.load_ranking_config(RANKING)
        values, reasons = ec.extract_metrics(parse_metrics(_perf_snapshot(mae=-1)), config)
        assert [r.code for r in reasons] == ["missing_metric:MAE"]
        assert set(values) == {"RMSE"}

        values, reasons = ec.extract_metrics(
            parse_metrics(_perf_snapshot()), ec.load_ranking_config({**RANKING, "series": "production"}),
        )
        assert reasons == []
        assert values["MAE"] == pytest.approx(2.1008672545869262)

    @pytest.mark.parametrize("raw, message", [
        ({"primary": "MAE", "segments": {}}, "unsupported ranking key"),
        ({"direction": "minimize"}, "weights or a primary"),
        ({"primary": "MAE", "direction": "down"}, "maximize or minimize"),
        ({"weights": {"MAE": "high"}}, "non-negative number"),
        ({"weights": {"MAE": float("nan")}}, "finite non-negative number"),
        ({"weights": {"MAE": float("inf")}}, "finite non-negative number"),
        ({"weights": {"MAE": float("-inf")}}, "finite non-negative number"),
        ({"weights": {"MAE": 0.0}}, "positive number"),
        ({"primary": "MAE", "weights": {"MAE": 0, "RMSE": 0}}, "positive number"),
        ({"primary": "MAE", "weights": {"MAE": 1.0}, "directions": {"R2Score": "maximize"}}, "unknown metric"),
        ({"primary": None}, "weights or a primary"),
        ({"primary": 123, "weights": {"MAE": 1.0}}, "primary must be a string"),
        ({"primary": "MAE", "series": ""}, "series must be a non-empty string"),
        ({"primary": "MAE", "series": "   "}, "series must be a non-empty string"),
        ({"primary": "MAE", "series": 123}, "series must be a non-empty string"),
    ])
    def test_invalid_ranking_files_are_rejected(self, raw, message):
        with pytest.raises(ValueError, match=message):
            ec.load_ranking_config(raw)

    def test_ranking_config_guards_null_series_and_primary_and_allows_valid_directions(self):
        config = ec.load_ranking_config({
            "primary": None,
            "series": None,
            "weights": {"MAE": 0.0, "RMSE": 1.0},
            "directions": {"RMSE": "minimize"},
        })
        assert config.primary == ""
        assert config.series == DEFAULT_SERIES
        assert config.directions == {"RMSE": "minimize"}

        with_primary = ec.load_ranking_config({
            "primary": "MAE",
            "weights": {"RMSE": 1.0},
            "directions": {"MAE": "minimize"},
        })
        assert with_primary.metric_names == ["MAE", "RMSE"]


class TestEvidentlyCompareCli:
    @staticmethod
    def _run(args: list[str], tmp_path: Path, client: EvidentlyClient | None = None, ranking=RANKING):
        output_file = tmp_path / "out.txt"
        ranking_path = tmp_path / "ranking.yaml"
        ranking_path.write_text(json.dumps(ranking))
        base = [
            "compare", "candidates", "--evidence-source", "evidently", "--ranking-criteria-file", str(ranking_path),
            "--evidently-url", URL, "--evidently-project", PROJECT, "--evidently-token", TOKEN,
        ]
        with patch("aip.outer.compare.EvidentlyClient", return_value=client), \
             patch.dict("os.environ", {"GITHUB_OUTPUT": str(output_file), "GITHUB_STEP_SUMMARY": str(tmp_path / "s.md")}):
            result = runner.invoke(outer_app, base + args)
        outputs = output_file.read_text(encoding="utf-8") if output_file.exists() else ""
        return result, outputs

    def test_ranks_trusted_candidates_and_excludes_untrusted_ones(self, tmp_path):
        reports = [
            _candidate(1, "job-best"),
            _candidate(2, "job-worse"),
            _candidate(3, "job-stale", hours_ago=48),
            _candidate(4, "job-other-model", **{"aip.model.name": "other"}),
            _candidate(5, "job-no-mae"),
            _candidate(6, "job-few-rows", sample_count="50"),
        ]
        snapshots = {_report_id(n): _perf_snapshot() for n in range(1, 7)}
        snapshots[_report_id(2)] = _perf_snapshot(mae=2.5)
        snapshots[_report_id(5)] = _perf_snapshot(mae=-1)
        client = _compare_client(reports, snapshots)

        result, outputs = self._run(
            ["--report-tag", "demo-performance", "--child-run-name", "performance",
             "--expected-tags", "aip.model.name=demo-model"],
            tmp_path, client,
        )
        assert result.exit_code == 0, result.output
        assert "best-run-id=job-best" in outputs
        assert f"report-url={URL}/projects/{PROJECT}/reports/{_report_id(1)}" in outputs
        assert '"aip.model.version": "7"' in outputs
        reasons = json.loads(next(line for line in outputs.splitlines() if line.startswith("reasons="))[8:])
        assert reasons == [
            "tag_mismatch:aip.model.name@job-other-model",
            "missing_metric:MAE@job-no-mae",
            "insufficient_samples@job-few-rows",
            "stale_evidence@job-stale",
        ]
        summary = (tmp_path / "s.md").read_text(encoding="utf-8")
        assert summary.index("job-best") < summary.index("job-worse") < summary.index("### Excluded")
        # Untrusted identity or freshness is decided from the report list, without downloading the snapshot.
        downloaded = {c.args[0].split("/")[-2] for c in client._session.get.call_args_list if "/download" in c.args[0]}
        assert downloaded == {_report_id(n) for n in (1, 2, 5, 6)}
        assert client._session.get.call_args_list[0].kwargs["headers"]["Authorization"] == f"Bearer {TOKEN}"
        assert TOKEN not in result.output

    def test_no_trusted_candidate_exits_2_and_lists_unmatched_run_ids(self, tmp_path):
        client = _compare_client([_candidate(1, "job-stale", hours_ago=48)], {})
        result, outputs = self._run(["--run-ids", "job-stale,job-missing"], tmp_path, client)
        assert result.exit_code == 2
        assert "best-run-id=\n" in outputs
        assert 'reasons=["no_report@job-missing", "stale_evidence@job-stale"]' in outputs

    @pytest.mark.parametrize("http_status, exit_code, best, reason", [
        (401, 2, "", "evidently_unauthorized"),
        (404, 0, "job-a", "evidently_not_found@job-b"),
    ])
    def test_snapshot_errors_exclude_a_deleted_report_but_abort_on_service_error(
        self, tmp_path, http_status, exit_code, best, reason,
    ):
        client = _compare_client([_candidate(1, "job-a"), _candidate(2, "job-b")], {_report_id(1): _perf_snapshot()})
        snapshot_calls = iter([None, MagicMock(ok=False, status_code=http_status)])

        original = client._session.get.side_effect

        def flaky(url, **kwargs):
            if "/download" in url:
                failure = next(snapshot_calls)
                if failure is not None:
                    return failure
            return original(url, **kwargs)

        client._session.get.side_effect = flaky
        result, outputs = self._run(["--report-tag", "demo-performance"], tmp_path, client)
        assert result.exit_code == exit_code, result.output
        assert f"best-run-id={best}\n" in outputs
        assert f'reasons=["{reason}"]' in outputs
        assert TOKEN not in result.output

    @pytest.mark.parametrize("args", [
        # MLflow-only inputs are rejected for the Evidently source rather than ignored.
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN, "--report-tag", "x", "--run-name", "daily"],
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--report-tag", "x"],  # gateway URL without a token
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN],  # neither report-tag nor run-ids
        ["--mlflow-url", "https://m", "--experiment-name", "e", "--report-tag", "x"],
        ["--mlflow-url", "https://m", "--experiment-name", "e", "--max-evidence-age-minutes", "1440"],
    ])
    def test_invalid_input_combinations_are_usage_errors(self, args, tmp_path):
        ranking_path = tmp_path / "ranking.yaml"
        ranking_path.write_text(json.dumps(RANKING))
        result = runner.invoke(outer_app, ["compare", "candidates", "--ranking-criteria-file", str(ranking_path), *args])
        assert result.exit_code == 2
        assert TOKEN not in result.output

    def test_evidently_only_ranking_keys_are_rejected_for_mlflow(self, tmp_path):
        ranking_path = tmp_path / "ranking.yaml"
        ranking_path.write_text(json.dumps(RANKING))
        with patch("aip.outer.compare.create_mlflow_client") as create_client:
            result = runner.invoke(outer_app, [
                "compare", "candidates", "--ranking-criteria-file", str(ranking_path),
                "--mlflow-url", "https://m", "--experiment-name", "e",
            ])
        assert result.exit_code == 2
        create_client.assert_not_called()

    def test_truncated_candidates_are_noted_in_step_summary(self, tmp_path):
        reports = [_candidate(1, "job-1"), _candidate(2, "job-2"), _candidate(3, "job-3")]
        snapshots = {_report_id(n): _perf_snapshot() for n in (1, 2, 3)}
        client = _compare_client(reports, snapshots)
        with patch.object(ec, "MAX_CANDIDATES", 2):
            result, _ = self._run(["--report-tag", "demo-performance"], tmp_path, client)
        assert result.exit_code == 0, result.output
        summary = (tmp_path / "s.md").read_text(encoding="utf-8")
        assert "More than 2 candidates matched; only the newest 2 were compared." in summary
