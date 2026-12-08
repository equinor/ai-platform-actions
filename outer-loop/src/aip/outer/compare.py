"""
Compare commands for Outer Loop Action.

Verbs:
  compare candidates — rank experiment runs (MLflow) or published Evidently reports by
                       weighted criteria, output the best run ID
"""

import json
from datetime import timedelta
from typing import Annotated, Optional

import typer

from . import evidently_compare as ec
from . import evidently_gate as eg
from .evaluate import EvidenceSource
from .evidently_backend import (
    EvidentlyClient,
    EvidentlyError,
    evidently_requires_token,
    parse_metrics,
    validate_evidently_url,
    validate_project_id,
)
from .util import (
    create_mlflow_client,
    empty_string_to_none,
    get_credential,
    github_output,
    github_step_summary,
    load_yaml_file,
)

app = typer.Typer()


@app.command()
def candidates(
    ctx: typer.Context,
    ranking_criteria_file: Annotated[str, typer.Option("--ranking-criteria-file")],
    mlflow_url: Annotated[Optional[str], typer.Option("--mlflow-url", callback=empty_string_to_none)] = None,
    experiment_name: Annotated[Optional[str], typer.Option("--experiment-name", callback=empty_string_to_none)] = None,
    run_ids: Annotated[Optional[str], typer.Option("--run-ids", callback=empty_string_to_none)] = None,
    run_name: Annotated[Optional[str], typer.Option("--run-name", callback=empty_string_to_none)] = None,
    child_run_name: Annotated[Optional[str], typer.Option("--child-run-name", callback=empty_string_to_none)] = None,
    token: Annotated[Optional[str], typer.Option("--token", callback=empty_string_to_none)] = None,
    expires_on: Annotated[Optional[str], typer.Option("--expires-on", callback=empty_string_to_none)] = None,
    evidence_source: Annotated[EvidenceSource, typer.Option("--evidence-source")] = EvidenceSource.mlflow,
    evidently_url: Annotated[Optional[str], typer.Option("--evidently-url", callback=empty_string_to_none)] = None,
    evidently_project: Annotated[Optional[str], typer.Option("--evidently-project", callback=empty_string_to_none)] = None,
    evidently_token: Annotated[Optional[str], typer.Option("--evidently-token", callback=empty_string_to_none)] = None,
    report_tag: Annotated[Optional[str], typer.Option("--report-tag", callback=empty_string_to_none)] = None,
    expected_tags: Annotated[Optional[str], typer.Option("--expected-tags", callback=empty_string_to_none)] = None,
    max_evidence_age_minutes: Annotated[int, typer.Option("--max-evidence-age-minutes", min=1)] = 1440,
):
    """
    Compare and rank training run candidates by weighted metrics (US2 — Candidate Comparison).

    --evidence-source mlflow (default): queries the MLFlow proxy for runs in the
    experiment (or a specified subset), scores each run according to a weighted
    ranking criteria YAML, and outputs the best run ID together with a ranked
    comparison table as a GitHub step summary.

    --evidence-source evidently: each published Evidently report matching
    --report-tag, --run-ids (aip.job.root) and --child-run-name (aip.job.node) is a
    candidate; only the newest report per job is kept. Candidates failing
    --expected-tags, freshness or min_sample_count, or missing a ranking metric, are
    excluded with reason codes. Exits 2 when no trusted candidate remains.

    Ranking criteria YAML format:
      primary: accuracy
      direction: maximize        # maximize | minimize (global default)
      directions:                # optional per-metric overrides
        loss: minimize
        accuracy: maximize
      weights:
        accuracy: 0.7
        f1_score: 0.3
    """
    if not ranking_criteria_file:
        typer.echo("[compare candidates] ERROR: --ranking-criteria-file is required", err=True)
        raise typer.Exit(1)

    if evidence_source == EvidenceSource.evidently:
        _evidently_candidates(
            ranking_criteria_file=ranking_criteria_file,
            run_ids=run_ids,
            child_run_name=child_run_name,
            evidently_url=evidently_url,
            evidently_project=evidently_project,
            evidently_token=evidently_token,
            report_tag=report_tag,
            expected_tags=expected_tags,
            max_evidence_age_minutes=max_evidence_age_minutes,
            mlflow_only={
                "--mlflow-url": mlflow_url,
                "--experiment-name": experiment_name,
                "--run-name": run_name,
                "--token": token,
                "--expires-on": expires_on,
            },
        )
        return

    evidently_only = [
        name for name, value in {
            "--evidently-url": evidently_url,
            "--evidently-project": evidently_project,
            "--evidently-token": evidently_token,
            "--report-tag": report_tag,
            "--expected-tags": expected_tags,
        }.items() if value
    ]
    # Compared by name: newer Typer vendors click, so ParameterSource is not importable portably.
    max_age_source = ctx.get_parameter_source("max_evidence_age_minutes")
    if getattr(max_age_source, "name", "DEFAULT") != "DEFAULT":
        evidently_only.append("--max-evidence-age-minutes")
    if evidently_only:
        raise typer.BadParameter(
            f"{', '.join(evidently_only)} require --evidence-source evidently"
        )

    if not mlflow_url:
        typer.echo("[compare candidates] ERROR: --mlflow-url is required", err=True)
        raise typer.Exit(1)
    if not experiment_name:
        typer.echo("[compare candidates] ERROR: --experiment-name is required", err=True)
        raise typer.Exit(1)
    if child_run_name and not run_name:
        typer.echo(
            "[compare candidates] ERROR: --child-run-name requires --run-name",
            err=True,
        )
        raise typer.Exit(1)

    typer.echo(f"[compare candidates] Experiment: {experiment_name}")
    typer.echo(f"[compare candidates] Ranking criteria file: {ranking_criteria_file}")

    criteria = load_yaml_file(ranking_criteria_file, "ranking criteria")
    evidently_keys = sorted(ec.EVIDENTLY_ONLY_RANKING_KEYS & set(criteria))
    if evidently_keys:
        raise typer.BadParameter(
            f"ranking key(s) {', '.join(evidently_keys)} require --evidence-source evidently"
        )

    run_id_list = [r.strip() for r in run_ids.split(",") if r.strip()] if run_ids else None

    if run_id_list and (run_name or child_run_name):
        typer.echo(
            "[compare candidates] WARNING: --run-ids overrides --run-name and --child-run-name",
            err=True,
        )
        run_name = None
        child_run_name = None

    if run_id_list:
        typer.echo(f"[compare candidates] Scoped to run IDs: {run_id_list}")
    elif run_name:
        typer.echo(f"[compare candidates] Scoped to run name: {run_name!r}")
    else:
        typer.echo("[compare candidates] Scoped to: (all experiment runs)")
    if child_run_name:
        typer.echo(f"[compare candidates] Scoped to child run name: {child_run_name!r}")

    expires_on_int = int(expires_on) if expires_on else None
    credential = get_credential(token, expires_on_int)
    client = create_mlflow_client(mlflow_url, credential)

    runs = client.compare_runs(
        experiment_name,
        run_ids=run_id_list,
        run_name=run_name,
        child_run_name=child_run_name,
    )
    if not runs:
        if child_run_name:
            typer.echo(
                f"[compare candidates] ERROR: no child runs named {child_run_name!r} found under parent runs named {run_name!r}",
                err=True,
            )
        else:
            typer.echo(f"[compare candidates] ERROR: no runs found in experiment '{experiment_name}'", err=True)
        raise typer.Exit(1)

    typer.echo(f"[compare candidates] Found {len(runs)} runs")

    weights: dict[str, float] = criteria.get("weights", {})
    direction: str = criteria.get("direction", "maximize")
    primary: str = criteria.get("primary", "")
    directions: dict[str, str] = criteria.get("directions", {})

    # If no weights defined, fall back to single primary metric
    if not weights and primary:
        weights = {primary: 1.0}

    scored_runs = []
    for run in runs:
        rid = run.get("run_id", "?")
        metrics = run.get("metrics", {})
        score = _compute_score(metrics, weights, direction, primary=primary, directions=directions)
        scored_runs.append({"run_id": rid, "metrics": metrics, "score": score})

    scored_runs.sort(key=lambda r: r["score"], reverse=True)
    best = scored_runs[0]

    typer.echo(f"[compare candidates] Best run: {best['run_id']} (score={best['score']:.4f})")

    # --- Build step summary table ---
    all_metric_names: list[str] = sorted(
        {m for run in scored_runs for m in run["metrics"].keys()}
    )
    header_cols = ["Rank", "Run ID"] + all_metric_names + ["Score"]
    sep_cols = ["-" * len(c) for c in header_cols]

    summary_lines = [
        "## Candidate Comparison",
        f"**Experiment:** `{experiment_name}`",
        "",
        "| " + " | ".join(header_cols) + " |",
        "| " + " | ".join(sep_cols) + " |",
    ]
    for rank, run in enumerate(scored_runs, start=1):
        metric_vals = [
            f"{run['metrics'].get(m, 'N/A'):.4f}" if isinstance(run["metrics"].get(m), float) else str(run["metrics"].get(m, "N/A"))
            for m in all_metric_names
        ]
        prefix = "🥇 " if rank == 1 else ""
        row = [str(rank), f"{prefix}`{run['run_id']}`"] + metric_vals + [f"{run['score']:.4f}"]
        summary_lines.append("| " + " | ".join(row) + " |")

    summary = "\n".join(summary_lines)
    github_step_summary(summary)

    github_output({
        "best-run-id": best["run_id"],
        "best-run-metrics": json.dumps(best["metrics"]),
        "summary": summary,
    })


# Service-level errors abort the comparison: ranking a partial candidate set could pick
# the wrong winner. A single report deleted between listing and download is excluded.
PER_REPORT_ERRORS = {"evidently_not_found"}


def _evidently_candidates(
    *,
    ranking_criteria_file: str,
    run_ids: Optional[str],
    child_run_name: Optional[str],
    evidently_url: Optional[str],
    evidently_project: Optional[str],
    evidently_token: Optional[str],
    report_tag: Optional[str],
    expected_tags: Optional[str],
    max_evidence_age_minutes: int,
    mlflow_only: dict[str, Optional[str]],
) -> None:
    """Rank the newest Evidently report of each matching job."""
    misplaced = [name for name, value in mlflow_only.items() if value]
    if misplaced:
        raise typer.BadParameter(
            f"{', '.join(misplaced)} cannot be used with --evidence-source evidently "
            "(use --evidently-token for Evidently authentication)"
        )
    if not evidently_url or not evidently_project:
        raise typer.BadParameter("--evidence-source evidently requires --evidently-url and --evidently-project")
    run_id_list = [r.strip() for r in run_ids.split(",") if r.strip()] if run_ids else []
    if not report_tag and not run_id_list:
        raise typer.BadParameter("--evidence-source evidently requires --report-tag or --run-ids")
    try:
        validate_evidently_url(evidently_url)
        validate_project_id(evidently_project)
        expected = eg.parse_expected_tags(expected_tags)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None
    if not evidently_token and evidently_requires_token(evidently_url):
        raise typer.BadParameter("--evidently-token is required for an Evidently URL outside the cluster")
    try:
        config = ec.load_ranking_config(load_yaml_file(ranking_criteria_file, "ranking criteria"))
    except ValueError as error:
        raise typer.BadParameter(f"invalid ranking criteria file: {error}") from None

    typer.echo(f"[compare candidates] Evidently project: {evidently_project}")
    typer.echo(
        f"[compare candidates] Report tag: {report_tag or '(any)'}  "
        f"Jobs: {','.join(run_id_list) or '(any)'}"
        + (f"  Node: {child_run_name}" if child_run_name else "")
    )
    typer.echo(f"[compare candidates] Ranking on series {config.series!r}: {', '.join(config.metric_names)}")

    client = EvidentlyClient(evidently_url, evidently_project, evidently_token)
    max_age = timedelta(minutes=max_evidence_age_minutes)
    ranked: list[dict] = []
    excluded: list[tuple[str, eg.Reason]] = []
    truncated = False
    try:
        selected, unmatched, truncated = ec.select_candidates(
            client.list_reports(),
            report_tag=report_tag,
            run_ids=run_id_list or None,
            child_run_name=child_run_name,
            limit=ec.MAX_CANDIDATES,
        )
        excluded.extend(unmatched)
        if truncated:
            typer.echo(
                f"[compare candidates] WARNING: comparing only the newest {ec.MAX_CANDIDATES} candidates",
                err=True,
            )
        if not selected and not unmatched:
            excluded.append(("", eg.Reason(
                "no_report", "no Evidently report matches the report tag and job identity",
            )))
        for report in selected:
            candidate = ec.candidate_id(report)
            issues = eg.validate_evidence(
                report, [], expected_tags=expected, max_age=max_age, min_sample_count=None,
            )
            if not issues:
                try:
                    metrics = parse_metrics(client.get_snapshot(report.id))
                except EvidentlyError as error:
                    if error.code not in PER_REPORT_ERRORS:
                        raise
                    issues = [eg.Reason(error.code, error.message)]
                else:
                    issues = eg.check_sample_count(report, metrics, config.min_sample_count)
                    values, problems = ec.extract_metrics(metrics, config)
                    issues += problems
            if issues:
                excluded.extend((candidate, issue) for issue in issues)
                continue
            score = _compute_score(
                values, config.weights, config.direction,
                primary=config.primary, directions=config.directions,
            )
            ranked.append({
                "run_id": candidate,
                "report": report,
                "report_url": client.report_url(report.id),
                "metrics": values,
                "score": score,
            })
    except EvidentlyError as error:
        ranked = []
        truncated = False
        excluded.append(("", eg.Reason(error.code, error.message)))

    # Stable sort: equal scores keep newest-first order.
    ranked.sort(key=lambda r: r["score"], reverse=True)
    best = ranked[0] if ranked else None
    reasons = [f"{r.code}@{c}" if c else r.code for c, r in excluded]

    typer.echo(f"[compare candidates] Ranked {len(ranked)} candidates, excluded {len({c for c, _ in excluded if c})}")
    for candidate, reason in excluded:
        typer.echo(f"[compare candidates]   {candidate or '-'}: {reason.code}: {reason.message}")
    if best:
        typer.echo(f"[compare candidates] Best run: {best['run_id']} (score={best['score']:.4f})")

    summary = _evidently_summary(ranked, excluded, config, report_tag, child_run_name, truncated=truncated)
    github_step_summary(summary)
    github_output({
        "best-run-id": best["run_id"] if best else "",
        "best-run-metrics": json.dumps(best["metrics"] if best else {}),
        "report-url": best["report_url"] if best else "",
        "evidence-tags": json.dumps(best["report"].metadata if best else {}, sort_keys=True),
        "reasons": json.dumps(reasons),
        "summary": summary,
    })

    if not best:
        typer.echo("[compare candidates] No trusted candidate — exiting with code 2")
        raise typer.Exit(2)


def _evidently_summary(
    ranked: list[dict],
    excluded: list[tuple[str, "eg.Reason"]],
    config: "ec.RankingConfig",
    report_tag: Optional[str],
    child_run_name: Optional[str],
    truncated: bool = False,
) -> str:
    identity = [f"**Report tag:** `{report_tag}`"] if report_tag else []
    if child_run_name:
        identity.append(f"**Node:** `{child_run_name}`")
    identity.append(f"**Series:** `{config.series}`")
    title = "## Candidate Comparison" if ranked else "## Candidate Comparison — NO TRUSTED CANDIDATE"
    lines = [title, "  ".join(identity), ""]
    if truncated:
        lines += [
            f"> **Note:** More than {ec.MAX_CANDIDATES} candidates matched; only the newest {ec.MAX_CANDIDATES} were compared.",
            "",
        ]

    if ranked:
        names = config.metric_names
        lines += [
            "| Rank | Candidate | Report | " + " | ".join(names) + " | Score |",
            "|------|-----------|--------|" + "".join("-" * (len(n) + 2) + "|" for n in names) + "-------|",
        ]
        for rank, run in enumerate(ranked, start=1):
            prefix = "🥇 " if rank == 1 else ""
            values = [f"{run['metrics'][n]:.4f}" for n in names]
            lines.append(
                f"| {rank} | {prefix}`{run['run_id']}` | [report]({run['report_url']}) | "
                + " | ".join(values) + f" | {run['score']:.4f} |"
            )
        lines.append("")
    if excluded:
        lines += ["### Excluded", *[
            f"- {f'`{c}` — ' if c else ''}`{r.code}` — {r.message}" for c, r in excluded
        ]]
    return "\n".join(lines)


def _compute_score(
    metrics: dict[str, float],
    weights: dict[str, float],
    direction: str,
    primary: str = "",
    directions: Optional[dict[str, str]] = None,
) -> float:
    """
    Compute a weighted score for a run.

    Uses per-metric direction from ``directions`` if specified, otherwise falls
    back to the global ``direction``.  Returns ``float('-inf')`` if the primary
    metric is absent so that run sorts to last place.
    """
    if primary and metrics.get(primary) is None:
        typer.echo(
            f"[compare candidates] WARNING: primary metric '{primary}' missing from run — ranked last",
            err=True,
        )
        return float("-inf")

    global_sign = 1.0 if direction == "maximize" else -1.0
    total_weight = sum(weights.values()) or 1.0
    score = 0.0
    for metric, weight in weights.items():
        value = metrics.get(metric)
        if value is not None:
            if directions and metric in directions:
                sign = 1.0 if directions[metric] == "maximize" else -1.0
            else:
                sign = global_sign
            score += sign * float(value) * (weight / total_weight)
    return score
