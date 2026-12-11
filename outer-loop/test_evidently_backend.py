"""Unit tests for the read-only Evidently UI REST client and snapshot parsing."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from aip.outer.evidently_backend import (
    EvidentlyClient,
    EvidentlyError,
    evidently_requires_token,
    numeric,
    parse_metrics,
    parse_tests,
    validate_evidently_url,
    validate_project_id,
)

DATA = Path(__file__).parent / "testdata" / "evidently"
PROJECT = "01a23b2d-ee4c-7e8a-b2c2-0f3c5e3a1f00"
REPORT_ID = "01a23b2d-ee98-78b2-9328-e9ffdf4b642c"
URL = "https://evidently.example.com/gateway"
TOKEN = "header.payload.signature-never-print"


def _load(name: str):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def _client_with_response(response=None, *, side_effect=None, url: str = URL, token: str | None = TOKEN) -> EvidentlyClient:
    client = EvidentlyClient(url, PROJECT, token)
    client._session = MagicMock()
    if side_effect is not None:
        client._session.get.side_effect = side_effect
    else:
        client._session.get.return_value = response
    return client


class TestUrlAndProjectValidation:
    @pytest.mark.parametrize("url, requires_token", [
        ("https://evidently.example.com", True),
        ("https://evidently.example.com/gateway/", True),
        ("https://evidently.example.com:8443/prefix", True),
        ("https://evil.svc.cluster.local.example.com", True),
        ("https://evidently.monitoring.svc.cluster.local", False),
        ("http://evidently.monitoring.svc.cluster.local:8000", False),
        ("HTTP://EVIDENTLY.NS.SVC.CLUSTER.LOCAL/prefix", False),
        ("http://localhost:8000", False),
        ("http://127.0.0.1:8000", False),
        ("http://[::1]:8000", False),
    ])
    def test_valid_urls_and_token_requirements(self, url, requires_token):
        validate_evidently_url(url)
        assert evidently_requires_token(url) is requires_token

    @pytest.mark.parametrize("url", [
        "http://evidently.example.com",
        "http://evidently.svc.cluster.local.attacker.com",
        "http://localhost.attacker.com",
        "ftp://evidently.example.com",
        "file:///etc/passwd",
        "",
        "not-a-url",
        "https://",
        "https://user:secret@evidently.example.com",
        "https://user@evidently.example.com",
        "https://evidently.example.com?token=abc",
        "https://evidently.example.com#section",
    ])
    def test_invalid_urls_are_rejected(self, url):
        with pytest.raises(ValueError, match="evidently-url"):
            validate_evidently_url(url)

    @pytest.mark.parametrize("raw", [
        PROJECT,
        PROJECT.upper(),
        f"{{{PROJECT.upper()}}}",
    ])
    def test_valid_project_id_is_canonicalized(self, raw):
        assert validate_project_id(raw) == PROJECT

    @pytest.mark.parametrize("raw", [
        "",
        "not-a-uuid",
        "../other-project",
        "01a23b2d-ee4c-7e8a-b2c2-0f3c5e3a1f0",
        None,
        123,
    ])
    def test_invalid_project_ids_are_rejected(self, raw):
        with pytest.raises(ValueError, match="evidently-project"):
            validate_project_id(raw)

    def test_client_strips_trailing_slash_and_validates_inputs(self):
        client = EvidentlyClient(f"{URL}/", PROJECT.upper(), TOKEN)
        assert client.report_url(REPORT_ID) == f"{URL}/projects/{PROJECT}/reports/{REPORT_ID}"

        with pytest.raises(ValueError, match="evidently-url"):
            EvidentlyClient("http://evidently.example.com", PROJECT, TOKEN)
        with pytest.raises(ValueError, match="evidently-project"):
            EvidentlyClient(URL, "not-a-uuid", TOKEN)


class TestEvidentlyClientHttp:
    def test_sends_bearer_token_only_when_provided(self):
        response = MagicMock(ok=True, status_code=200)
        response.json.return_value = []

        authed = _client_with_response(response, url=URL, token=TOKEN)
        assert authed.list_reports() == []
        headers = authed._session.get.call_args.kwargs["headers"]
        assert headers == {"Accept": "application/json", "Authorization": f"Bearer {TOKEN}"}

        in_cluster = _client_with_response(
            response, url="http://evidently.monitoring.svc.cluster.local:8000", token=None,
        )
        assert in_cluster.list_reports() == []
        headers = in_cluster._session.get.call_args.kwargs["headers"]
        assert headers == {"Accept": "application/json"}

    @pytest.mark.parametrize("status_code, expected_code", [
        (401, "evidently_unauthorized"),
        (403, "evidently_unauthorized"),
        (404, "evidently_not_found"),
        (500, "evidently_unavailable"),
        (503, "evidently_unavailable"),
    ])
    def test_http_error_statuses_map_to_reason_codes(self, status_code, expected_code):
        client = _client_with_response(MagicMock(ok=False, status_code=status_code))
        with pytest.raises(EvidentlyError) as exc_info:
            client.list_reports()
        assert exc_info.value.code == expected_code
        assert str(status_code) in exc_info.value.message
        assert TOKEN not in exc_info.value.message

    @pytest.mark.parametrize("error, expected_type", [
        (requests.ConnectionError(f"failed with {TOKEN}"), "ConnectionError"),
        (requests.Timeout("timed out"), "Timeout"),
    ])
    def test_network_errors_map_to_evidently_unavailable(self, error, expected_type):
        client = _client_with_response(side_effect=error)
        with pytest.raises(EvidentlyError) as exc_info:
            client.list_reports()
        assert exc_info.value.code == "evidently_unavailable"
        assert expected_type in exc_info.value.message
        assert TOKEN not in exc_info.value.message

    def test_non_json_response_maps_to_evidently_invalid_response(self):
        response = MagicMock(ok=True, status_code=200)
        response.json.side_effect = ValueError("Expecting value")
        client = _client_with_response(response)
        with pytest.raises(EvidentlyError) as exc_info:
            client.list_reports()
        assert exc_info.value.code == "evidently_invalid_response"

    def test_unexpected_json_shapes_map_to_evidently_invalid_response(self):
        response = MagicMock(ok=True, status_code=200)
        response.json.return_value = {"unexpected": "dict"}
        client = _client_with_response(response)
        with pytest.raises(EvidentlyError) as exc_info:
            client.list_reports()
        assert exc_info.value.code == "evidently_invalid_response"

        response.json.return_value = ["unexpected", "list"]
        with pytest.raises(EvidentlyError) as exc_info:
            client.get_snapshot(REPORT_ID)
        assert exc_info.value.code == "evidently_invalid_response"

    def test_get_snapshot_uses_json_format_canonical_uuid_and_rejects_bad_id(self):
        response = MagicMock(ok=True, status_code=200)
        response.json.return_value = {"metrics": [], "tests": []}
        client = _client_with_response(response)

        snapshot = client.get_snapshot(REPORT_ID.upper())
        assert snapshot == {"metrics": [], "tests": []}
        args, kwargs = client._session.get.call_args
        assert args == (f"{URL}/api/projects/{PROJECT}/{REPORT_ID}/download",)
        assert kwargs["params"] == {"report_format": "json"}
        assert kwargs["timeout"] == 60

        with pytest.raises(ValueError):
            client.get_snapshot("not-a-uuid")


class TestListReportsParsing:
    def test_omits_none_metadata_values_and_stringifies_other_values(self):
        reports = copy.deepcopy(_load("reports.json"))
        reports[0]["metadata"].update({
            "aip.job.root": None,
            "sample_count": None,
            "zero": 0,
            "flag": False,
            "empty": "",
        })
        response = MagicMock(ok=True, status_code=200)
        response.json.return_value = reports
        parsed = _client_with_response(response).list_reports()

        meta = parsed[0].metadata
        assert "aip.job.root" not in meta
        assert "sample_count" not in meta
        assert meta["zero"] == "0"
        assert meta["flag"] == "False"
        assert meta["empty"] == ""

    @pytest.mark.parametrize("metadata, tags", [
        (None, None),
        (["not", "a", "mapping"], ["tag-a", 42]),
    ])
    def test_handles_null_or_non_dict_metadata_and_tags(self, metadata, tags):
        response = MagicMock(ok=True, status_code=200)
        response.json.return_value = [{"id": REPORT_ID, "timestamp": None, "metadata": metadata, "tags": tags}]
        parsed = _client_with_response(response).list_reports()
        assert len(parsed) == 1
        assert parsed[0].metadata == {}
        assert parsed[0].tags == (() if tags is None else ("tag-a", "42"))

    def test_skips_non_dict_entries_and_invalid_report_ids(self):
        response = MagicMock(ok=True, status_code=200)
        response.json.return_value = [
            "not-a-dict",
            None,
            {"id": "not-a-uuid"},
            {"id": None},
            {"id": REPORT_ID.upper(), "tags": ["ok"], "metadata": {}},
        ]
        parsed = _client_with_response(response).list_reports()
        assert [r.id for r in parsed] == [REPORT_ID]

    @pytest.mark.parametrize("raw_ts, expected", [
        ("2026-12-03T10:13:12.015448", datetime(2026, 12, 3, 10, 13, 12, 15448)),
        ("2026-12-03T10:13:12Z", datetime(2026, 12, 3, 10, 13, 12, tzinfo=timezone.utc)),
        ("2026-12-03T12:13:12+02:00", datetime(2026, 12, 3, 12, 13, 12, tzinfo=timezone(timedelta(hours=2)))),
        ("not-a-timestamp", None),
        (None, None),
        (1234567890, None),
    ])
    def test_parses_timestamps_and_ignores_invalid_values(self, raw_ts, expected):
        response = MagicMock(ok=True, status_code=200)
        response.json.return_value = [{"id": REPORT_ID, "timestamp": raw_ts, "metadata": {}, "tags": []}]
        parsed = _client_with_response(response).list_reports()
        assert parsed[0].timestamp == expected


class TestSnapshotParsing:
    def test_parse_metrics_extracts_metric_v2_and_filters_config_keys(self):
        snapshot = {
            "metrics": [
                {
                    "id": "m1",
                    "metric_name": "MAE(regression_name=default)",
                    "config": {
                        "type": "evidently:metric_v2:MAE",
                        "regression_name": "default",
                        "tests": [{"type": "ignored"}],
                    },
                    "value": {"mean": 1.5, "std": 0.2},
                },
                {
                    "id": "m2",
                    "config": {"type": "evidently:metric_v2:RowCount"},
                    "value": 40,
                },
                {
                    "id": "legacy",
                    "metric_name": "Legacy",
                    "config": {"type": "evidently:metric_v1:MAE"},
                    "value": 9.9,
                },
            ]
        }
        metrics = parse_metrics(snapshot)
        assert [(m.name, m.display_name, m.params, m.value) for m in metrics] == [
            ("MAE", "MAE(regression_name=default)", {"regression_name": "default"}, {"mean": 1.5, "std": 0.2}),
            ("RowCount", "evidently:metric_v2:RowCount", {}, 40),
        ]
        assert parse_metrics({}) == []

    def test_parse_tests_resolves_metric_names_and_fallbacks(self):
        snapshot = {
            "metrics": [{"id": "m1", "metric_name": "RowCount()"}],
            "tests": [
                {
                    "id": "ge",
                    "name": "Row count >= 10",
                    "description": "40 >= 10",
                    "status": "success",
                    "metric_config": {"metric_id": "m1"},
                },
                {
                    "id": "fallback-id",
                    "status": "warning",
                    "metric_config": {"metric_id": "unknown-metric"},
                },
                {},
            ],
        }
        tests = parse_tests(snapshot)
        assert [(t.name, t.description, t.status, t.metric) for t in tests] == [
            ("Row count >= 10", "40 >= 10", "SUCCESS", "RowCount()"),
            ("fallback-id", "", "WARNING", "fallback-id"),
            ("test", "", "", "unknown"),
        ]
        assert parse_tests({}) == []


class TestNumeric:
    @pytest.mark.parametrize("raw, expected", [
        (0, 0.0),
        (-5, -5.0),
        (42, 42.0),
        (0.0, 0.0),
        (3.14, 3.14),
        (-1.5, -1.5),
        ("42", 42.0),
        (" -2.5 ", -2.5),
        ("1e-3", 0.001),
    ])
    def test_accepts_finite_numbers_and_numeric_strings(self, raw, expected):
        assert numeric(raw) == pytest.approx(expected)

    @pytest.mark.parametrize("raw", [
        True,
        False,
        None,
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "NaN",
        "inf",
        "-inf",
        "Infinity",
        "",
        "   ",
        "abc",
        {},
        [],
    ])
    def test_rejects_booleans_non_finite_and_non_numeric_values(self, raw):
        assert numeric(raw) is None
