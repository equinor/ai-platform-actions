"""
Read-only Evidently UI client and snapshot parsing for the Outer Loop Action.

Uses the Evidently UI REST API directly: the 0.7.x SDK ``RemoteWorkspace.list_runs`` and
``get_run`` are not implemented, and the SDK would add a heavy dependency tree to the image.

Endpoints (Evidently 0.7.x):
  GET {base}/api/projects/{project}/reports                                -> report list
  GET {base}/api/projects/{project}/{report}/download?report_format=json   -> snapshot
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional
from urllib.parse import urlsplit

import requests

from .util import _make_requests_session

CLUSTER_SERVICE_SUFFIX = ".svc.cluster.local"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
METRIC_TYPE_PREFIX = "evidently:metric_v2:"


class EvidentlyError(Exception):
    """Evidence could not be read; ``code`` is a stable reason code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class EvidentlyReport:
    id: str
    timestamp: Optional[datetime]
    tags: tuple[str, ...]
    metadata: dict[str, str]


@dataclass(frozen=True)
class MetricResult:
    name: str
    display_name: str
    params: dict[str, Any] = field(default_factory=dict)
    value: Any = None


@dataclass(frozen=True)
class TestResult:
    name: str
    description: str
    status: str
    metric: str


def _hostname(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def validate_evidently_url(url: str) -> None:
    """Allow HTTPS, or plain HTTP to in-cluster or loopback services only."""
    parsed = urlsplit(url)
    hostname = _hostname(url)
    plain_http_ok = parsed.scheme == "http" and (
        hostname.endswith(CLUSTER_SERVICE_SUFFIX) or hostname in LOOPBACK_HOSTS
    )
    if (
        not hostname
        or not (parsed.scheme == "https" or plain_http_ok)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "evidently-url must be an https:// URL, or http:// to a "
            f"*{CLUSTER_SERVICE_SUFFIX} or loopback host, without credentials, query or fragment"
        )


def evidently_requires_token(url: str) -> bool:
    """The in-cluster service is unauthenticated; the external gateway needs a bearer token."""
    hostname = _hostname(url)
    return not (hostname.endswith(CLUSTER_SERVICE_SUFFIX) or hostname in LOOPBACK_HOSTS)


def validate_project_id(project_id: str) -> str:
    try:
        return str(uuid.UUID(project_id))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("evidently-project must be an Evidently project UUID") from None


def _parse_timestamp(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


class EvidentlyClient:
    """Read-only client for one Evidently project."""

    def __init__(self, base_url: str, project_id: str, token: Optional[str] = None):
        validate_evidently_url(base_url)
        self._base_url = base_url.rstrip("/")
        self._project_id = validate_project_id(project_id)
        self._token = token
        self._session = _make_requests_session()

    def report_url(self, report_id: str) -> str:
        return f"{self._base_url}/projects/{self._project_id}/reports/{report_id}"

    def _get(self, path: str, params: Optional[dict] = None, timeout: int = 30) -> Any:
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            response = self._session.get(
                f"{self._base_url}{path}", headers=headers, params=params, timeout=timeout
            )
        except requests.RequestException as error:
            raise EvidentlyError(
                "evidently_unavailable",
                f"Evidently request failed: {type(error).__name__}",
            ) from None
        if response.status_code in (401, 403):
            raise EvidentlyError(
                "evidently_unauthorized",
                f"Evidently rejected the token (HTTP {response.status_code}); "
                "check evidently-token audience and expiry",
            )
        if response.status_code == 404:
            raise EvidentlyError(
                "evidently_not_found",
                "Evidently project or report not found (HTTP 404)",
            )
        if not response.ok:
            raise EvidentlyError(
                "evidently_unavailable",
                f"Evidently returned HTTP {response.status_code}",
            )
        try:
            return response.json()
        except ValueError:
            raise EvidentlyError(
                "evidently_invalid_response",
                "Evidently returned a non-JSON response; check evidently-url",
            ) from None

    def list_reports(self) -> list[EvidentlyReport]:
        data = self._get(f"/api/projects/{self._project_id}/reports")
        if not isinstance(data, list):
            raise EvidentlyError("evidently_invalid_response", "Unexpected Evidently report list")
        reports = []
        for item in data:
            if not isinstance(item, dict):
                continue
            try:
                report_id = str(uuid.UUID(str(item.get("id"))))
            except ValueError:
                continue
            metadata = item.get("metadata") or {}
            reports.append(EvidentlyReport(
                id=report_id,
                timestamp=_parse_timestamp(item.get("timestamp")),
                tags=tuple(str(tag) for tag in item.get("tags") or ()),
                metadata={
                    str(k): str(v) for k, v in metadata.items() if v is not None
                } if isinstance(metadata, dict) else {},
            ))
        return reports

    def get_snapshot(self, report_id: str) -> dict:
        data = self._get(
            f"/api/projects/{self._project_id}/{uuid.UUID(report_id)}/download",
            params={"report_format": "json"},
            timeout=60,
        )
        if not isinstance(data, dict):
            raise EvidentlyError("evidently_invalid_response", "Unexpected Evidently snapshot")
        return data


# ---------------------------------------------------------------------------
# Snapshot parsing
# ---------------------------------------------------------------------------

def parse_metrics(snapshot: dict) -> list[MetricResult]:
    """Return metric results keyed by short type name (``MAE``) plus their parameters."""
    results = []
    for item in snapshot.get("metrics") or ():
        config = item.get("config") or {}
        metric_type = str(config.get("type", ""))
        if not metric_type.startswith(METRIC_TYPE_PREFIX):
            continue
        params = {k: v for k, v in config.items() if k not in {"type", "tests"}}
        results.append(MetricResult(
            name=metric_type[len(METRIC_TYPE_PREFIX):],
            display_name=str(item.get("metric_name") or metric_type),
            params=params,
            value=item.get("value"),
        ))
    return results


def parse_tests(snapshot: dict) -> list[TestResult]:
    metric_names = {
        item.get("id"): str(item.get("metric_name") or "")
        for item in snapshot.get("metrics") or ()
    }
    results = []
    for item in snapshot.get("tests") or ():
        metric_id = (item.get("metric_config") or {}).get("metric_id")
        results.append(TestResult(
            name=str(item.get("name") or item.get("id") or "test"),
            description=str(item.get("description") or ""),
            status=str(item.get("status") or "").upper(),
            metric=metric_names.get(metric_id) or str(item.get("id") or "unknown"),
        ))
    return results


def numeric(value: Any) -> Optional[float]:
    """Return a finite float, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None
