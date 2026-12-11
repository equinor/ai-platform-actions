"""Source-specific CLI option checks shared by evaluate gate and compare candidates."""

import typer

from .evidently_backend import evidently_requires_token, validate_evidently_url, validate_project_id
from .evidently_common import parse_expected_tags


def _supplied_flags(ctx: typer.Context, *names: str) -> list[str]:
    return [f"--{name}" for name in names if ctx.params.get(name.replace("-", "_"))]


def validate_mlflow_source(ctx: typer.Context, *, gate_on_tests: bool = False) -> None:
    misplaced = _supplied_flags(
        ctx, "evidently-url", "evidently-project", "evidently-token", "report-tag", "expected-tags",
    )
    if gate_on_tests:
        misplaced.append("--gate-on tests")
    # Newer Typer vendors click, so compare ParameterSource by name.
    max_age_source = ctx.get_parameter_source("max_evidence_age_minutes")
    if getattr(max_age_source, "name", "DEFAULT") != "DEFAULT":
        misplaced.append("--max-evidence-age-minutes")
    if misplaced:
        raise typer.BadParameter(f"{', '.join(misplaced)} require --evidence-source evidently")


def require_evidently_source(ctx: typer.Context, url: str | None, project: str | None) -> tuple[str, str]:
    """Reject MLflow-only flags and require both parts of the Evidently endpoint."""
    misplaced = _supplied_flags(ctx, "mlflow-url", "experiment-name", "run-name", "token", "expires-on")
    if misplaced:
        raise typer.BadParameter(
            f"{', '.join(misplaced)} cannot be used with --evidence-source evidently "
            "(use --evidently-token for Evidently authentication)"
        )
    if not url or not project:
        raise typer.BadParameter("--evidence-source evidently requires --evidently-url and --evidently-project")
    return url, project


def validate_evidently_options(
    url: str, project: str, token: str | None, expected_tags: str | None
) -> dict[str, str]:
    """Validate connection settings and return the parsed expected tags."""
    try:
        validate_evidently_url(url)
        validate_project_id(project)
        expected = parse_expected_tags(expected_tags)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None
    if not token and evidently_requires_token(url):
        raise typer.BadParameter("--evidently-token is required for an Evidently URL outside the cluster")
    return expected
