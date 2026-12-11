"""Tests for compare candidates with --evidence-source evidently.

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
import requests
from typer.testing import CliRunner

from aip.outer import evidently_compare as ec
from aip.outer.evidently_backend import EvidentlyClient, EvidentlyReport, MetricResult, parse_metrics
from aip.outer.evidently_common import DEFAULT_SERIES
from aip.outer.main import app as outer_app

DATA = Path(__file__).parent / "testdata" / "evidently"
PROJECT = "01a23b2d-ee4c-7e8a-b2c2-0f3c5e3a1f00"
URL = "https://evidently.example.com/gateway"
TOKEN = "header.payload.signature-never-print"

RANKING = {"primary": "MAE", "direction": "minimize", "weights": {"MAE": 0.7, "RMSE": 0.3}, "min_sample_count": 100}

runner = CliRunner()


def _load(name: str):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def _report_id(n: int) -> str:
    return f"01a23b2d-0000-7000-8000-{n:012d}"


def _candidate(n: int, job: str | None, *, hours_ago: float | None = None, **metadata) -> dict:
    """A copy of the recorded performance report; by default lower ``n`` is newer."""
    report = copy.deepcopy(_load("reports.json")[0])
    observed = datetime.now(timezone.utc) - timedelta(hours=hours_ago if hours_ago is not None else 1 + n / 100)
    report.update(id=_report_id(n), timestamp=observed.replace(tzinfo=None).isoformat())
    report["metadata"].update({"aip.observed_at": observed.isoformat(), **metadata})
    if job is None:
        report["metadata"].pop("aip.job.root", None)
    else:
        report["metadata"]["aip.job.root"] = job
    return report


def _perf_snapshot(mae: float | None = None, *, r2: float | None = None, rmse: float | None = None) -> dict:
    """The recorded regression snapshot with optional candidate metric overrides (``mae=-1`` drops MAE)."""
    snapshot = _load("snapshot-demo-performance.json")
    for item in list(snapshot["metrics"]):
        config = item["config"]
        if config.get("regression_name") != "default":
            continue
        if config["type"].endswith(":MAE"):
            if mae == -1:
                snapshot["metrics"].remove(item)
            elif mae is not None:
                item["value"]["mean"] = mae
        elif config["type"].endswith(":R2Score") and r2 is not None:
            item["value"] = r2
        elif config["type"].endswith(":RMSE") and rmse is not None:
            item["value"] = rmse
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


def _parse_output_field(outputs: str, key: str) -> str:
    prefix = f"{key}="
    return next(line[len(prefix):] for line in outputs.splitlines() if line.startswith(prefix))


class TestRankingConfig:
    def test_primary_only_defaults_to_unit_weight_and_maximize(self):
        config = ec.load_ranking_config({"primary": "R2Score"})
        assert config.primary == "R2Score"
        assert config.direction == "maximize"
        assert config.weights == {"R2Score": 1.0}
        assert config.metric_names == ["R2Score"]
        assert config.series == DEFAULT_SERIES

        minimize = ec.load_ranking_config({"primary": "MAE", "direction": "minimize"})
        assert minimize.weights == {"MAE": 1.0}
        assert minimize.direction == "minimize"

    def test_null_series_and_primary_partial_zero_weight_and_valid_directions(self):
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

    @pytest.mark.parametrize("raw, message", [
        (None, "non-empty mapping"),
        ({}, "non-empty mapping"),
        ([], "non-empty mapping"),
        ({"primary": "MAE", "segments": {}}, "unsupported ranking key"),
        ({"direction": "minimize"}, "weights or a primary"),
        ({"primary": "MAE", "direction": "down"}, "direction must be maximize or minimize"),
        ({"primary": "MAE", "directions": {"MAE": "sideways"}}, "directions values must be maximize or minimize"),
        ({"primary": "MAE", "directions": "minimize"}, "directions values must be maximize or minimize"),
        ({"primary": "MAE", "weights": {"MAE": 1.0}, "directions": {"R2Score": "maximize"}}, "unknown metric"),
        ({"weights": "bad"}, "weights must be a mapping"),
        ({"weights": {"MAE": "high"}}, "finite non-negative number"),
        ({"weights": {"MAE": -0.5, "RMSE": 1.5}}, "finite non-negative number"),
        ({"weights": {"MAE": True}}, "finite non-negative number"),
        ({"weights": {"MAE": False}}, "finite non-negative number"),
        ({"weights": {"MAE": float("nan")}}, "finite non-negative number"),
        ({"weights": {"MAE": float("inf")}}, "finite non-negative number"),
        ({"weights": {"MAE": float("-inf")}}, "finite non-negative number"),
        ({"weights": {"MAE": 10**400}}, "finite non-negative number"),
        ({"weights": {"MAE": 1e308, "RMSE": 1e308}}, "finite positive number"),
        ({"weights": {"MAE": 0.0}}, "positive number"),
        ({"primary": "MAE", "weights": {"MAE": 0, "RMSE": 0}}, "positive number"),
        ({"primary": None}, "weights or a primary"),
        ({"primary": 123, "weights": {"MAE": 1.0}}, "primary must be a string"),
        ({"primary": "MAE", "series": ""}, "series must be a non-empty string"),
        ({"primary": "MAE", "series": "   "}, "series must be a non-empty string"),
        ({"primary": "MAE", "series": 123}, "series must be a non-empty string"),
        ({"primary": "MAE", "min_sample_count": True}, "positive integer"),
        ({"primary": "MAE", "min_sample_count": False}, "positive integer"),
        ({"primary": "MAE", "min_sample_count": 0}, "positive integer"),
        ({"primary": "MAE", "min_sample_count": 1.5}, "positive integer"),
    ])
    def test_invalid_ranking_files_are_rejected(self, raw, message):
        with pytest.raises(ValueError, match=message):
            ec.load_ranking_config(raw)


class TestEvidentlyCompare:
    def test_candidate_id_falls_back_to_report_id_when_job_root_missing_or_empty(self):
        with_job = EvidentlyReport(_report_id(1), None, (), {"aip.job.root": "job-a"})
        missing = EvidentlyReport(_report_id(2), None, (), {})
        empty = EvidentlyReport(_report_id(3), None, (), {"aip.job.root": ""})
        assert ec.candidate_id(with_job) == "job-a"
        assert ec.candidate_id(missing) == _report_id(2)
        assert ec.candidate_id(empty) == _report_id(3)

    def test_selection_keeps_newest_report_per_job_and_deduplicates_run_ids(self):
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
            reports,
            report_tag=None,
            run_ids=["job-b", "job-x", "job-y", "job-x", "job-b"],
            child_run_name=None,
        )
        assert [r.id for r in selected] == [_report_id(3)]
        assert [(job, r.code) for job, r in unmatched] == [("job-x", "no_report"), ("job-y", "no_report")]

        _, _, truncated = ec.select_candidates(reports, report_tag=None, run_ids=None, child_run_name=None, limit=2)
        assert truncated

    def test_selection_keeps_distinct_candidates_when_job_root_is_missing(self):
        reports = _parsed([
            _candidate(1, None, hours_ago=2),
            _candidate(2, None, hours_ago=1),
        ])
        selected, unmatched, truncated = ec.select_candidates(
            reports, report_tag="demo-performance", run_ids=None, child_run_name=None,
        )
        assert [r.id for r in selected] == [_report_id(2), _report_id(1)]
        assert (unmatched, truncated) == ([], False)

    def test_missing_invalid_and_ambiguous_ranking_metrics_exclude_candidate(self):
        config = ec.load_ranking_config(RANKING)
        values, reasons = ec.extract_metrics(parse_metrics(_perf_snapshot(mae=-1)), config)
        assert [r.code for r in reasons] == ["missing_metric:MAE"]
        assert set(values) == {"RMSE"}

        values, reasons = ec.extract_metrics(
            parse_metrics(_perf_snapshot()), ec.load_ranking_config({**RANKING, "series": "production"}),
        )
        assert reasons == []
        assert values["MAE"] == pytest.approx(2.1008672545869262)

        problematic = [
            MetricResult("MAE", "MAE", {"regression_name": "default"}, {"mean": float("nan")}),
            MetricResult("RMSE", "RMSE", {"regression_name": "default"}, {"count": 1.0, "share": 0.25}),
        ]
        values, reasons = ec.extract_metrics(problematic, config)
        assert values == {}
        assert [r.code for r in reasons] == ["invalid_metric:MAE", "ambiguous_metric:RMSE"]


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
        reasons = json.loads(_parse_output_field(outputs, "reasons"))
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

    def test_score_tie_breaking_keeps_newest_report_first(self, tmp_path):
        # Older report appears earlier in API payload, but tied scores must prefer the newer report.
        reports = [
            _candidate(1, "job-older", hours_ago=4),
            _candidate(2, "job-newer", hours_ago=1),
        ]
        snapshots = {_report_id(1): _perf_snapshot(mae=1.5), _report_id(2): _perf_snapshot(mae=1.5)}
        client = _compare_client(reports, snapshots)

        result, outputs = self._run(["--report-tag", "demo-performance"], tmp_path, client)
        assert result.exit_code == 0, result.output
        assert _parse_output_field(outputs, "best-run-id") == "job-newer"
        summary = (tmp_path / "s.md").read_text(encoding="utf-8")
        assert summary.index("job-newer") < summary.index("job-older")

    @pytest.mark.parametrize("ranking, winner", [
        ({"primary": "R2Score", "direction": "maximize"}, "job-high-r2"),
        ({"primary": "MAE", "direction": "minimize"}, "job-low-mae"),
    ])
    def test_primary_only_ranking_supports_maximize_and_minimize(self, tmp_path, ranking, winner):
        reports = [_candidate(1, "job-high-r2"), _candidate(2, "job-low-mae")]
        snapshots = {
            _report_id(1): _perf_snapshot(mae=2.5, r2=0.98),
            _report_id(2): _perf_snapshot(mae=1.1, r2=0.80),
        }
        client = _compare_client(reports, snapshots)

        result, outputs = self._run(["--report-tag", "demo-performance"], tmp_path, client, ranking=ranking)
        assert result.exit_code == 0, result.output
        assert _parse_output_field(outputs, "best-run-id") == winner
        metrics = json.loads(_parse_output_field(outputs, "best-run-metrics"))
        assert list(metrics) == [ranking["primary"]]

    def test_per_metric_directions_override_global_direction(self, tmp_path):
        # job-clean has better R2 (0.95 vs 0.90) AND lower MAE (1.0 vs 3.0).
        # Under global maximize without directions, MAE=3.0 would falsely lift job-noisy.
        reports = [_candidate(1, "job-noisy"), _candidate(2, "job-clean")]
        snapshots = {
            _report_id(1): _perf_snapshot(mae=3.0, r2=0.90),
            _report_id(2): _perf_snapshot(mae=1.0, r2=0.95),
        }
        ranking = {
            "primary": "R2Score",
            "direction": "maximize",
            "weights": {"R2Score": 0.5, "MAE": 0.5},
            "directions": {"MAE": "minimize"},
        }
        client = _compare_client(reports, snapshots)

        result, outputs = self._run(["--report-tag", "demo-performance"], tmp_path, client, ranking=ranking)
        assert result.exit_code == 0, result.output
        assert _parse_output_field(outputs, "best-run-id") == "job-clean"

    def test_missing_job_root_falls_back_to_report_id_in_outputs_and_exclusions(self, tmp_path):
        reports = [
            _candidate(1, None, hours_ago=1),
            _candidate(2, None, hours_ago=2),
            _candidate(3, None, hours_ago=48),
        ]
        snapshots = {
            _report_id(1): _perf_snapshot(mae=2.2),
            _report_id(2): _perf_snapshot(mae=1.2),
        }
        client = _compare_client(reports, snapshots)

        result, outputs = self._run(["--report-tag", "demo-performance"], tmp_path, client)
        assert result.exit_code == 0, result.output
        assert _parse_output_field(outputs, "best-run-id") == _report_id(2)
        assert json.loads(_parse_output_field(outputs, "reasons")) == [f"stale_evidence@{_report_id(3)}"]

    def test_duplicate_run_ids_are_deduplicated_in_cli(self, tmp_path):
        reports = [_candidate(1, "job-a")]
        client = _compare_client(reports, {_report_id(1): _perf_snapshot()})

        result, outputs = self._run(
            ["--run-ids", "job-a, job-a, job-missing, job-missing"], tmp_path, client,
        )
        assert result.exit_code == 0, result.output
        assert _parse_output_field(outputs, "best-run-id") == "job-a"
        assert json.loads(_parse_output_field(outputs, "reasons")) == ["no_report@job-missing"]

    def test_row_count_fallback_satisfies_min_sample_count(self, tmp_path):
        report = _candidate(1, "job-rowcount")
        report["metadata"].pop("sample_count", None)
        client = _compare_client([report], {_report_id(1): _perf_snapshot()})

        result, outputs = self._run(["--report-tag", "demo-performance"], tmp_path, client)
        assert result.exit_code == 0, result.output
        assert _parse_output_field(outputs, "best-run-id") == "job-rowcount"

    def test_no_trusted_candidate_exits_2_and_lists_unmatched_run_ids(self, tmp_path):
        client = _compare_client([_candidate(1, "job-stale", hours_ago=48)], {})
        result, outputs = self._run(["--run-ids", "job-stale,job-missing"], tmp_path, client)
        assert result.exit_code == 2
        assert "best-run-id=\n" in outputs
        assert 'reasons=["no_report@job-missing", "stale_evidence@job-stale"]' in outputs

    def test_no_matching_reports_for_tag_exits_2_with_no_report(self, tmp_path):
        client = _compare_client([], {})
        result, outputs = self._run(["--report-tag", "demo-performance"], tmp_path, client)
        assert result.exit_code == 2
        assert "best-run-id=\n" in outputs
        assert json.loads(_parse_output_field(outputs, "reasons")) == ["no_report"]

    @pytest.mark.parametrize("failure, exit_code, best, reason", [
        (MagicMock(ok=False, status_code=404), 0, "job-a", "evidently_not_found@job-b"),
        (MagicMock(ok=False, status_code=401), 2, "", "evidently_unauthorized"),
        (MagicMock(ok=False, status_code=403), 2, "", "evidently_unauthorized"),
        (MagicMock(ok=False, status_code=500), 2, "", "evidently_unavailable"),
        (requests.ConnectionError("connection reset"), 2, "", "evidently_unavailable"),
        ("non-json", 2, "", "evidently_invalid_response"),
    ])
    def test_snapshot_errors_exclude_single_404_but_abort_on_service_error(
        self, tmp_path, failure, exit_code, best, reason,
    ):
        client = _compare_client([_candidate(1, "job-a"), _candidate(2, "job-b")], {_report_id(1): _perf_snapshot()})
        snapshot_calls = iter([None, failure])
        original = client._session.get.side_effect

        def flaky(url, **kwargs):
            if "/download" in url:
                step = next(snapshot_calls)
                if isinstance(step, Exception):
                    raise step
                if step == "non-json":
                    bad = MagicMock(ok=True, status_code=200)
                    bad.json.side_effect = ValueError("not json")
                    return bad
                if step is not None:
                    return step
            return original(url, **kwargs)

        client._session.get.side_effect = flaky
        result, outputs = self._run(["--report-tag", "demo-performance"], tmp_path, client)
        assert result.exit_code == exit_code, result.output
        assert f"best-run-id={best}\n" in outputs
        assert f'reasons=["{reason}"]' in outputs
        assert TOKEN not in result.output

    def test_sole_candidate_404_exits_2_with_excluded_reason(self, tmp_path):
        client = _compare_client([_candidate(1, "job-a")], {})
        original = client._session.get.side_effect

        def missing_snapshot(url, **kwargs):
            if "/download" in url:
                return MagicMock(ok=False, status_code=404)
            return original(url, **kwargs)

        client._session.get.side_effect = missing_snapshot
        result, outputs = self._run(["--report-tag", "demo-performance"], tmp_path, client)
        assert result.exit_code == 2
        assert "best-run-id=\n" in outputs
        assert json.loads(_parse_output_field(outputs, "reasons")) == ["evidently_not_found@job-a"]

    def test_in_cluster_url_succeeds_without_token(self, tmp_path):
        output_file = tmp_path / "out.txt"
        ranking_path = tmp_path / "ranking.yaml"
        ranking_path.write_text(json.dumps(RANKING))
        in_cluster_url = "http://evidently.monitoring.svc.cluster.local:8000"
        client = _compare_client([_candidate(1, "job-a")], {_report_id(1): _perf_snapshot()})
        client._base_url = in_cluster_url
        client._token = None
        with patch("aip.outer.compare.EvidentlyClient", return_value=client) as client_cls, \
             patch.dict("os.environ", {"GITHUB_OUTPUT": str(output_file), "GITHUB_STEP_SUMMARY": str(tmp_path / "s.md")}):
            result = runner.invoke(outer_app, [
                "compare", "candidates", "--evidence-source", "evidently",
                "--ranking-criteria-file", str(ranking_path),
                "--evidently-url", in_cluster_url, "--evidently-project", PROJECT,
                "--report-tag", "demo-performance",
            ])
        assert result.exit_code == 0, result.output
        assert _parse_output_field(output_file.read_text(encoding="utf-8"), "best-run-id") == "job-a"
        client_cls.assert_called_once_with(in_cluster_url, PROJECT, None)

    @pytest.mark.parametrize("args", [
        # MLflow-only inputs are rejected for the Evidently source rather than ignored.
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN, "--report-tag", "x", "--run-name", "daily"],
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--report-tag", "x"],  # gateway URL without a token
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN],  # neither report-tag nor run-ids
        ["--evidence-source", "evidently", "--evidently-url", URL, "--evidently-project", PROJECT,
         "--evidently-token", TOKEN, "--report-tag", "x", "--expected-tags", "a=1\na=2"],
        ["--mlflow-url", "https://m", "--experiment-name", "e", "--report-tag", "x"],
        ["--mlflow-url", "https://m", "--experiment-name", "e", "--max-evidence-age-minutes", "1440"],
    ])
    def test_invalid_input_combinations_are_usage_errors(self, args, tmp_path):
        ranking_path = tmp_path / "ranking.yaml"
        ranking_path.write_text(json.dumps(RANKING))
        result = runner.invoke(outer_app, ["compare", "candidates", "--ranking-criteria-file", str(ranking_path), *args])
        assert result.exit_code == 2
        assert TOKEN not in result.output

    @pytest.mark.parametrize("bad_ranking", [
        {"weights": {"MAE": 0.0}},
        {"primary": "MAE", "directions": {"MAE": "sideways"}},
        {"primary": "MAE", "weights": {"MAE": True}},
    ])
    def test_invalid_ranking_file_is_usage_error(self, tmp_path, bad_ranking):
        result, _ = self._run(["--report-tag", "demo-performance"], tmp_path, client=None, ranking=bad_ranking)
        assert result.exit_code == 2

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
