# Outer Loop Action

A unified GitHub Action for ML experiment analytics and evaluation: evaluate gates, compare candidates, report on experiments, check monitoring signals, and apply decision policies.

> **⚠️ Implementation status:** The action is designed and structured but has not been fully tested end-to-end. All commands are implemented and wired up; treat this as a preview.

## Overview

The Outer Loop action provides a single entry point for all post-training and production-monitoring workflows. It uses a `verb` + `subject` pattern (e.g. `evaluate gate`, `compare candidates`) to route requests to the appropriate command module. Authentication is handled via a token from the `azLogin` action or, when running locally, via `DefaultAzureCredential`. All metric data is read through an MLFlow backend — either an **MLFlow proxy** service or directly from an **AzureML workspace tracking URI** — except that `evaluate gate` and `compare candidates` can instead read published **Evidently** reports. The action does not call Azure ML directly except where noted.

### Container output

Every command defaults to GitHub output (`--output github`). To consume a
result in an application, configure authentication in the container and run:

```bash
docker run --rm outer-loop report experiment --mlflow-url "$MLFLOW_URL" \
  --experiment-name "$EXPERIMENT" --output json
```

Parse stdout as one object. For this command, `summary` contains the Markdown
report. A rejected gate or missing evidence can return a result with exit code
1 or 2. See the [container output contract](../how-to-use.md#container-output).

### Commands

| Verb | Subject | Purpose |
|------|---------|---------|
| `evaluate` | `gate` | Compare MLflow run metrics or an Evidently report against thresholds or Evidently tests; exit 1 on failure |
| `evaluate` | `policy` | Apply decision policy rules to monitoring signals |
| `compare` | `candidates` | Rank MLflow runs or Evidently reports by weighted metrics; output best run |
| `report` | `experiment` | Generate an experiment summary and post it as a step summary |
| `check` | `monitoring` | Read latest drift/quality signals and emit a monitoring report |

---

## Commands

### `evaluate gate` — Evaluation Gates

Fetches metrics from MLFlow for a specific run (or the latest run in the experiment if `run-id` is omitted), compares each metric against the constraints in `thresholds-file`, and outputs a pass/fail result. If any metric fails or is missing the action exits with code 1, blocking downstream steps.

**Required inputs:** `mlflow-url`, `experiment-name`, `thresholds-file`  
**Optional inputs:** `run-id`, `child-run-name`, `token`, `expires-on`

Run selection:

| Inputs | Run evaluated |
|--------|---------------|
| `run-id` | That run. |
| `run-id` + `child-run-name` | The child of `run-id` with that MLflow/Studio display name. |
| neither | The latest run in the experiment. |

Use `run-id` + `child-run-name` for pipeline runs: the inner-loop `waitfor job` command returns the **parent** run ID, while the metrics you want to gate on usually belong to one specific child job. `child-run-name` requires `run-id`, and the command fails if the name matches zero or more than one child — the error lists the parent's available child display names.

**Thresholds file format:**

```yaml
accuracy:
  min: 0.85
f1_score:
  min: 0.80
loss:
  max: 0.15
```

See [outer-loop-config.md](outer-loop-config.md#thresholdsyaml----used-by-evaluate-gate) for the full format reference.

**Outputs:** `result` (`pass` | `fail`), `resolved-run-id` (the run actually evaluated), `summary` (Markdown table)

Set `fail-on: error` to exit 0 when the result is `fail`, so a rejected candidate is a normal workflow outcome that later steps branch on.

#### Gating on an Evidently report

With `evidence-source: evidently` the gate reads the same evidence people review in the Evidently UI, through the Evidently UI REST API.

**Required inputs:** `evidently-url`, `evidently-project`, and `report-tag` or `run-id`; plus `thresholds-file` when `gate-on: thresholds` (default)  
**Optional inputs:** `evidently-token`, `run-id`, `child-run-name`, `expected-tags`, `gate-on`, `fail-on`, `max-evidence-age-minutes` (default 1440)  
**Not allowed:** `mlflow-url`, `experiment-name`, `token`, `expires-on`

1. **Select** the newest report that has the `report-tag` tag and, when given, the `aip.job.root` = `run-id` and `aip.job.node` = `child-run-name` metadata.
2. **Trust** the report: every `expected-tags` line (`key=value`) must equal the report metadata; the report must be younger than `max-evidence-age-minutes` (from the timezone-aware `aip.observed_at` metadata, else the report timestamp read as UTC); and the sample count must reach the thresholds file's `min_sample_count`.
3. **Decide** with `gate-on: thresholds` (the thresholds file, including comparative rules against other series such as `production` or `persistence`) or `gate-on: tests` (Evidently test outcomes: `FAIL` → `fail`, `WARNING` → `warning`, `ERROR` → `insufficient-evidence`).

| Result | Meaning | Exit code |
|--------|---------|-----------|
| `pass` | All rules or tests pass | 0 |
| `warning` | Only non-critical Evidently tests failed | 0 |
| `fail` | A rule or critical test failed | 1, or 0 with `fail-on: error` |
| `insufficient-evidence` | No matching report, untrusted identity, stale, too few samples, absent metric, or Evidently unreachable/unauthorized | 2 |

**Authentication:** pass an authenticated JWT for the Evidently gateway as `evidently-token`; it is sent as `Authorization: Bearer`. It is required unless `evidently-url` is an in-cluster `http://*.svc.cluster.local` service. Mask the token (`::add-mask::`) in the step that produces it, because step inputs are printed in the log.

**Outputs:** `result`, `reasons` (JSON list of reason codes such as `regression_vs:MAE:production` or `stale_evidence`), `report-url`, `resolved-run-id` (the Evidently report ID), `evidence-tags` (JSON report metadata), `summary`

See [outer-loop-config.md](outer-loop-config.md#evidently-reports-evidence-source-evidently) for the thresholds rules.

---

### `evaluate policy` — Decision Policies

Reads the latest monitoring run from MLFlow (experiment `monitoring-<model-name>`, or `experiment-name` if supplied directly), applies the rules in `policy-config-file`, and outputs a recommended action.

Possible recommended actions: `retrain` | `data-refresh` | `label-improvement` | `feature-change` | `code-fix` | `no-change`

**Required inputs:** `mlflow-url`, `policy-config-file`  
**Optional inputs:** `model-name` or `experiment-name`, `model-version`, `endpoint-name`, `deployment-name`, `max-evidence-age-minutes`, `min-sample-count`, `token`, `expires-on`

**Policy config file format:**

```yaml
version: pilot-v1
drift_threshold: 0.10
performance_drop_threshold: 0.05
label_quality_threshold: 0.05
data_staleness_threshold: 0.20
feature_drift_threshold: 0.15
code_issue_threshold: 0.10
actions:
  on_drift: retrain
  on_performance_drop: retrain
  on_label_quality: label-improvement
  on_data_staleness: data-refresh
  on_feature_drift: feature-change
  on_code_issue: code-fix
  default: no-change
```

See [outer-loop-config.md](outer-loop-config.md#policyyaml----used-by-evaluate-policy) for the full format reference.

The selected action is the first matching rule, but every matched rule is retained in the decision record. Missing, stale, undersized, or identity-mismatched evidence returns `result: insufficient-evidence` and exits with code 2.

**Outputs:** `result` (recommended action string), `decision-id` (deterministic idempotency key), `decision` (JSON record), `summary` (Markdown table of signals)

---

### `compare candidates` — Candidate Comparison

Queries MLFlow for all runs in the experiment (or a scoped subset), scores each run using a weighted combination of metrics defined in `ranking-criteria-file`, and outputs the best run ID together with a ranked comparison table posted as a GitHub step summary.

**Required inputs:** `mlflow-url`, `experiment-name`, `ranking-criteria-file`  
**Optional inputs:** `run-ids`, `run-name`, `child-run-name`, `token`, `expires-on`

Scoping options (mutually exclusive — `run-ids` wins if both are supplied, with a warning):

| Option | Effect |
|--------|--------|
| *(neither)* | Compares all runs in the experiment (up to 100). |
| `run-ids` | Compares only the specified comma-separated run IDs. |
| `run-name` | Compares only runs whose MLflow display name (`mlflow.runName` tag) exactly matches the given value. Useful when multiple training jobs reuse the same experiment name but have distinct display names and you don't know the individual run IDs. |
| `run-name` + `child-run-name` | Compares only child runs with the given MLflow/Studio display name under matching parent pipeline runs. |

**Ranking criteria file format:**

```yaml
primary: accuracy
direction: maximize      # maximize | minimize
weights:
  accuracy: 0.7
  f1_score: 0.3
```

See [outer-loop-config.md](outer-loop-config.md#rankingyaml----used-by-compare-candidates) for the full format reference.

**Outputs:** `best-run-id`, `best-run-metrics` (JSON), `summary` (Markdown ranked table)

#### Ranking Evidently reports

With `evidence-source: evidently` each published Evidently report is a candidate, for example the `performance` report of every training pipeline run. Candidates are ranked on the metrics that people review in the Evidently UI.

**Required inputs:** `ranking-criteria-file`, `evidently-url`, `evidently-project`, and `report-tag` or `run-ids`  
**Optional inputs:** `evidently-token`, `run-ids`, `child-run-name`, `expected-tags`, `max-evidence-age-minutes` (default 1440)  
**Not allowed:** `mlflow-url`, `experiment-name`, `run-name`, `token`, `expires-on`

1. **Select** every report that has the `report-tag` tag and, when given, an `aip.job.root` listed in `run-ids` and the `aip.job.node` = `child-run-name` metadata. Only the newest report of each `aip.job.root` is kept, so a re-published evaluation does not compete with itself. At most 100 candidates are compared, newest first.
2. **Trust** each candidate with the same checks as the Evidently gate: `expected-tags`, freshness (`max-evidence-age-minutes`), and the ranking file's `min_sample_count`.
3. **Rank** the trusted candidates with the ranking file. Keys are Evidently metric types (`MAE`, `RMSE`, `R2Score`, …) read from the ranking file's `series` (default `default`, the candidate). Equal scores keep the newer report first.

A candidate that fails a trust check, or misses a ranking metric, is **excluded** and listed with a reason code. A missing metric is never treated as 0. The command exits 2 when no trusted candidate remains, or when Evidently is unreachable or rejects the token. A partial ranking is never published.

**Outputs:**

| Output | Content |
|--------|---------|
| `best-run-id` | The winner's `aip.job.root`, or its report ID when that metadata is absent. |
| `best-run-metrics` | JSON of the ranking metrics. |
| `report-url` | The winner's report. |
| `evidence-tags` | JSON metadata of the winning report, e.g. `aip.model.version`. |
| `reasons` | JSON list of exclusions as `code@candidate`, e.g. `stale_evidence@job-12` or `missing_metric:MAE@job-13`. |
| `summary` | Ranked table plus the excluded candidates. |

---

### `report experiment` — Experiment Tracking

Fetches the 20 most recent runs from MLFlow for the named experiment, computes a metric trend (latest run vs. the run before it), and renders a Markdown report that is posted as a GitHub step summary.

**Required inputs:** `mlflow-url`, `experiment-name`  
**Optional inputs:** `token`, `expires-on`

**Outputs:** `summary` (Markdown report with trend table and run list)

---

### `check monitoring` — Monitoring Signals

Reads the latest monitoring run from MLFlow. The monitoring experiment is resolved as `monitoring-<model-name>` unless `experiment-name` is provided directly. Known signals include:

| Signal | Key |
|--------|-----|
| Data Drift | `data_drift` |
| Prediction Drift | `prediction_drift` |
| Performance Drop | `performance_drop` |
| Label Quality Drop | `label_quality_drop` |
| Missing Value Rate | `missing_rate` |

Threshold interpretation belongs to the versioned policy, not the monitoring report.

Autonomous decisions require these MLFlow tags: `aip.monitoring.schema_version=1`, `aip.model.name`, `aip.model.version`, `aip.endpoint.name`, `aip.deployment.name`, and a timezone-aware `aip.observed_at`. Metrics must include `sample_count`.

**Required inputs:** `mlflow-url`  
**Optional inputs:** `model-name` or `experiment-name`, `model-version`, `endpoint-name`, `deployment-name`, `max-evidence-age-minutes`, `min-sample-count`, `token`, `expires-on`

**Outputs:** `result` and `signals` (JSON-encoded signals), `evidence-status`, `evidence-issues`, `summary`. Invalid evidence exits with code 2.

---

## Inputs

### Authentication

| Input | Description | Required |
|-------|-------------|----------|
| `token` | Access token from the `azLogin` action. Not needed when running locally. | No |
| `expires-on` | Token expiry as epoch seconds, from the `azLogin` action. | No |

### MLFlow backend

| Input | Description | Required |
|-------|-------------|----------|
| `mlflow-url` | MLFlow backend URL or AzureML tracking URI. Accepts `https://` proxy URLs (e.g. `https://mlflow-proxy.cluster.aurora.equinor.com`) or `azureml://` tracking URIs from an AzureML workspace. | Yes, except `evaluate gate` and `compare candidates` with `evidence-source: evidently` |

### Evidently backend (`evaluate gate`, `compare candidates`)

| Input | Description | Required |
|-------|-------------|----------|
| `evidence-source` | `mlflow` (default) or `evidently`. | No |
| `evidently-url` | Evidently UI base URL: `https://` gateway, or `http://` to an in-cluster `*.svc.cluster.local` service. | With `evidently` |
| `evidently-project` | Evidently project UUID. | With `evidently` |
| `evidently-token` | Authenticated JWT for the Evidently gateway, sent as a bearer token. Not needed in-cluster. | Gateway only |
| `report-tag` | Evidently report tag to gate on, or whose reports are the candidates. | `report-tag` or `run-id` (gate) / `run-ids` (compare) |
| `expected-tags` | Newline-separated `key=value` pairs that must equal the report metadata; a mismatch excludes a compare candidate. | No |
| `gate-on` | `thresholds` (default) or `tests` (`evaluate gate` only). | No |
| `fail-on` | `fail` (default): exit 1 on `fail`. `error`: exit 0 on `fail`; missing or untrusted evidence still exits 2. Also applies to the MLflow gate. (`evaluate gate` only) | No |
| `max-evidence-age-minutes` | Maximum report age (default 1440). | No |

### Experiment / run targeting

| Input | Description | Required |
|-------|-------------|----------|
| `experiment-name` | Azure ML / MLFlow experiment name. | No |
| `run-id` | Single MLFlow run ID. For `evaluate gate`, the run to evaluate, or the parent run when `child-run-name` is also supplied. | No |
| `run-ids` | Comma-separated list of run IDs for `compare candidates`. With `evidence-source: evidently`, matched against the `aip.job.root` report metadata. | No |
| `run-name` | Filter `compare candidates` to runs with this exact display name (`mlflow.runName` tag). Ignored when `run-ids` is also supplied. MLflow only. | No |
| `child-run-name` | Exact MLflow/Studio display name of a child run. For `compare candidates`, filters children under parents selected by `run-name` (ignored when `run-ids` is supplied). For `evaluate gate` (MLflow), selects which child of `run-id` to evaluate. With `evidence-source: evidently`, matches `aip.job.node` on both commands and may be paired with `report-tag` even without `run-id` / `run-ids`. | No |

### Config files

| Input | Description | Required |
|-------|-------------|----------|
| `thresholds-file` | Path to YAML file with metric pass/fail thresholds (`evaluate gate`). | No |
| `ranking-criteria-file` | Path to YAML file with ranking criteria (`compare candidates`). | No |
| `policy-config-file` | Path to YAML file with decision policy rules (`evaluate policy`). | No |

### Reserved Azure ML workspace inputs

| Input | Description | Required |
|-------|-------------|----------|
| `subscription-id` | Reserved for future Azure ML SDK operations; currently rejected if supplied. | No |
| `resource-group` | Reserved for future Azure ML SDK operations; currently rejected if supplied. | No |
| `workspace-name` | Reserved for future Azure ML SDK operations; currently rejected if supplied. | No |

### Model

| Input | Description | Required |
|-------|-------------|----------|
| `model-name` | Azure ML registered model name. | No |
| `model-version` | Azure ML registered model version. | No |

---

## Outputs

| Output | Description |
|--------|-------------|
| `result` | `pass`/`fail` for `evaluate gate` (plus `warning`/`insufficient-evidence` with Evidently); recommended action string for `evaluate policy`; JSON signals for `check monitoring`. |
| `resolved-run-id` | Run ID actually evaluated by `evaluate gate`, after child/latest resolution (the Evidently report ID with `evidence-source: evidently`). |
| `report-url` | Evidently UI link to the report evaluated by `evaluate gate`, or to the winning candidate's report (`compare candidates`). |
| `reasons` | JSON list of reason codes behind an Evidently gate result, or of excluded candidates as `code@candidate` (`compare candidates`). |
| `evidence-tags` | JSON object with the metadata of the evaluated Evidently report, or of the winning candidate's report. |
| `best-run-id` | Run ID of the best candidate (`compare candidates` only); with Evidently, the winner's `aip.job.root`. |
| `best-run-metrics` | JSON-encoded metrics of the best candidate run (`compare candidates` only). |
| `summary` | Human-readable Markdown summary, also posted as a GitHub step summary. |

---

## Usage Examples

### Evaluate a training gate

```yaml
- name: Evaluate gate
  id: gate
  uses: equinor/ai-platform-actions/outer-loop@main
  with:
    verb: evaluate
    subject: gate
    token: ${{ steps.azLogin.outputs.token }}
    expires-on: ${{ steps.azLogin.outputs.expires-on }}
    mlflow-url: https://mlflow-proxy.cluster.aurora.equinor.com
    experiment-name: my-training-experiment
    run-id: ${{ steps.train.outputs.run-id }}
    thresholds-file: .azureml/thresholds.yaml

- name: Use gate result
  run: echo "Gate result: ${{ steps.gate.outputs.result }}"
```

### Evaluate a training gate using an AzureML tracking URI

```yaml
- name: Evaluate gate (AzureML direct)
  id: gate
  uses: equinor/ai-platform-actions/outer-loop@main
  with:
    verb: evaluate
    subject: gate
    mlflow-url: azureml://swedencentral.api.azureml.ms/mlflow/v1.0/subscriptions/${{ vars.SUBSCRIPTION_ID }}/resourceGroups/${{ vars.RESOURCE_GROUP }}/providers/Microsoft.MachineLearningServices/workspaces/${{ vars.WORKSPACE_NAME }}
    experiment-name: my-training-experiment
    run-id: ${{ steps.train.outputs.run-id }}
    thresholds-file: .azureml/thresholds.yaml
```

### Evaluate a specific child job of a pipeline run

`waitfor job` returns the parent (pipeline) run ID, so name the child job that holds the metrics.

```yaml
- name: Evaluate gate on the evaluation step
  id: gate
  uses: equinor/ai-platform-actions/outer-loop@main
  with:
    verb: evaluate
    subject: gate
    token: ${{ steps.azLogin.outputs.token }}
    expires-on: ${{ steps.azLogin.outputs.expires-on }}
    mlflow-url: https://mlflow-proxy.cluster.aurora.equinor.com
    experiment-name: my-training-experiment
    run-id: ${{ steps.waitfor.outputs.run-id }}
    child-run-name: evaluate_test
    thresholds-file: .azureml/thresholds.yaml

- name: Show which run was gated
  run: echo "Evaluated run: ${{ steps.gate.outputs.resolved-run-id }}"
```

### Gate a candidate on an Evidently regression report

The pipeline's evaluation node publishes a report tagged `demo-performance` with `aip.job.root` / `aip.job.node` metadata. A rejection is a normal outcome (`fail-on: error`); the promotion job runs only on `pass`.

```yaml
- name: Evaluate performance gate
  id: gate
  uses: equinor/ai-platform-actions/outer-loop@main
  with:
    verb: evaluate
    subject: gate
    evidence-source: evidently
    evidently-url: ${{ vars.EVIDENTLY_URL }}
    evidently-project: ${{ vars.EVIDENTLY_PROJECT_ID }}
    evidently-token: ${{ steps.evidently-login.outputs.token }}   # authenticated JWT, masked
    report-tag: demo-performance
    run-id: ${{ steps.submit.outputs.version }}
    child-run-name: performance
    thresholds-file: ./outer-loop/experiments/demo-promotion-gate.yaml
    expected-tags: |
      aip.model.name=${{ env.MODEL_NAME }}
    fail-on: error

- name: Show gate outcome
  run: |
    echo "Result: ${{ steps.gate.outputs.result }} reasons: ${{ steps.gate.outputs.reasons }}"
    echo "Report: ${{ steps.gate.outputs.report-url }}"
```

For a data-quality gate, set `gate-on: tests` and omit `thresholds-file`; non-critical Evidently tests then give `warning`, critical ones `fail`.

### Compare candidate runs and promote the best

```yaml
- name: Compare candidates
  id: compare
  uses: equinor/ai-platform-actions/outer-loop@main
  with:
    verb: compare
    subject: candidates
    token: ${{ steps.azLogin.outputs.token }}
    expires-on: ${{ steps.azLogin.outputs.expires-on }}
    mlflow-url: https://mlflow-proxy.cluster.aurora.equinor.com
    experiment-name: my-training-experiment
    ranking-criteria-file: .azureml/ranking.yaml

- name: Share best model
  uses: equinor/ai-platform-actions/inner-loop@main
  with:
    verb: share
    subject: model
    run-id: ${{ steps.compare.outputs.best-run-id }}
    # ... other share inputs
```

### Compare candidates filtered by run display name

When an experiment accumulates runs from different training jobs that share the same
experiment name but have distinct display names (set via `mlflow.set_tag("mlflow.runName", "baseline-v2")`
or `mlflow.start_run(run_name="baseline-v2")`), use `run-name` to scope the comparison:

```yaml
- name: Compare baseline-v2 candidates
  id: compare
  uses: equinor/ai-platform-actions/outer-loop@main
  with:
    verb: compare
    subject: candidates
    mlflow-url: azureml://swedencentral.api.azureml.ms/mlflow/v1.0/subscriptions/${{ vars.SUBSCRIPTION_ID }}/resourceGroups/${{ vars.RESOURCE_GROUP }}/providers/Microsoft.MachineLearningServices/workspaces/${{ vars.WORKSPACE_NAME }}
    experiment-name: my-training-experiment
    run-name: baseline-v2
    ranking-criteria-file: .azureml/ranking.yaml
```

If you know the exact run IDs, `run-ids` takes precedence and `run-name` is ignored (with a warning).

### Compare a named pipeline component across parent jobs

To compare only one component of repeated AzureML pipeline jobs, use the stable parent
pipeline name with the stable component display name. The action resolves the parent runs,
then selects only child runs linked through MLflow's `mlflow.parentRunId` tag.

```yaml
- name: Compare evaluation components
  id: compare
  uses: equinor/ai-platform-actions/outer-loop@main
  with:
    verb: compare
    subject: candidates
    mlflow-url: azureml://swedencentral.api.azureml.ms/mlflow/v1.0/subscriptions/${{ vars.SUBSCRIPTION_ID }}/resourceGroups/${{ vars.RESOURCE_GROUP }}/providers/Microsoft.MachineLearningServices/workspaces/${{ vars.WORKSPACE_NAME }}
    experiment-name: temporal-equipment-health
    run-name: temporal-equipment-health
    child-run-name: evaluate_test
    ranking-criteria-file: .azureml/ranking.yaml
```

### Rank training runs on their Evidently regression reports

Each training pipeline run publishes a `demo-performance` report with `aip.job.root` / `aip.job.node` metadata. Rank the runs on the candidate series and pick the winner's model version from `evidence-tags`:

```yaml
- name: Compare candidates
  id: compare
  uses: equinor/ai-platform-actions/outer-loop@main
  with:
    verb: compare
    subject: candidates
    evidence-source: evidently
    evidently-url: ${{ vars.EVIDENTLY_URL }}
    evidently-project: ${{ vars.EVIDENTLY_PROJECT_ID }}
    evidently-token: ${{ steps.evidently-login.outputs.token }}   # authenticated JWT, masked
    report-tag: demo-performance
    child-run-name: performance
    run-ids: ${{ needs.train-a.outputs.job }},${{ needs.train-b.outputs.job }}   # optional
    expected-tags: |
      aip.model.name=${{ env.MODEL_NAME }}
    ranking-criteria-file: ./outer-loop/experiments/demo-ranking.yaml

- name: Show winner
  run: |
    echo "Best job: ${{ steps.compare.outputs.best-run-id }}"
    echo "Model version: ${{ fromJSON(steps.compare.outputs.evidence-tags)['aip.model.version'] }}"
    echo "Excluded: ${{ steps.compare.outputs.reasons }}"
```

```yaml
# ./outer-loop/experiments/demo-ranking.yaml
primary: MAE
direction: minimize
weights: {MAE: 0.7, RMSE: 0.3}
min_sample_count: 100
```

Gate the winner afterwards with `evaluate gate` (`run-id: <best-run-id>`) to check it also beats the baselines.

### Report on an experiment

```yaml
- name: Report experiment
  uses: equinor/ai-platform-actions/outer-loop@main
  with:
    verb: report
    subject: experiment
    token: ${{ steps.azLogin.outputs.token }}
    expires-on: ${{ steps.azLogin.outputs.expires-on }}
    mlflow-url: https://mlflow-proxy.cluster.aurora.equinor.com
    experiment-name: my-training-experiment
```

### Check monitoring signals and apply a decision policy

```yaml
- name: Check monitoring
  id: monitoring
  uses: equinor/ai-platform-actions/outer-loop@main
  with:
    verb: check
    subject: monitoring
    token: ${{ steps.azLogin.outputs.token }}
    expires-on: ${{ steps.azLogin.outputs.expires-on }}
    mlflow-url: https://mlflow-proxy.cluster.aurora.equinor.com
    model-name: my-registered-model
    model-version: "7"
    endpoint-name: my-batch-endpoint
    deployment-name: production-7
    max-evidence-age-minutes: "60"
    min-sample-count: "100"

- name: Evaluate policy
  id: policy
  uses: equinor/ai-platform-actions/outer-loop@main
  with:
    verb: evaluate
    subject: policy
    token: ${{ steps.azLogin.outputs.token }}
    expires-on: ${{ steps.azLogin.outputs.expires-on }}
    mlflow-url: https://mlflow-proxy.cluster.aurora.equinor.com
    model-name: my-registered-model
    model-version: "7"
    endpoint-name: my-batch-endpoint
    deployment-name: production-7
    max-evidence-age-minutes: "60"
    min-sample-count: "100"
    policy-config-file: .azureml/policy.yaml

- name: Trigger retrain if recommended
  if: steps.policy.outputs.result == 'retrain'
  run: echo "Policy recommends retraining — triggering pipeline"
```

---

## Architecture

### Structure

The action is organized into modular Python files under `src/aip/outer/`:

| File | Purpose |
|------|---------|
| `action_entrypoint.py` | Validates GitHub Action inputs and builds a command-specific CLI invocation |
| `main.py` | Registers sub-typers for each verb and remains the direct CLI entry point |
| `evaluate.py` | `evaluate gate` and `evaluate policy` commands |
| `evidently_backend.py` | Read-only Evidently UI REST client (report list, JSON snapshot) and snapshot parsing |
| `evidently_common.py` | Shared report identity, tag parsing, freshness and sample-count checks, and metric lookup |
| `evidently_cli.py` | Source-specific CLI flag checks and validation of Evidently connection settings and expected tags |
| `evidently_gate.py` | Evidently gate logic: report selection, thresholds and test outcomes |
| `evidently_compare.py` | Evidently candidate logic: ranking-file validation, candidate selection (newest report per job), metric extraction |
| `compare.py` | `compare candidates` command |
| `report.py` | `report experiment` command |
| `check.py` | `check monitoring` command |
| `util.py` | MLFlow backend protocol, proxy client, AzureML backend, factory function, authentication helpers, GitHub output utilities |

### Command routing

`main.py` registers one `typer` sub-app per verb:

```
aip.outer.main
  ├── evaluate  →  evaluate.py  (gate, policy)
  ├── compare   →  compare.py   (candidates)
  ├── report    →  report.py    (experiment)
  └── check     →  check.py     (monitoring)
```

`action.yaml` exposes its inputs as `INPUT_*` environment variables. The container entrypoint (`python -m aip.outer.action_entrypoint`) validates the selected command, omits blank and inapplicable inputs, and then invokes the Typer application. Direct CLI users can continue to run `python -m aip.outer.main`.

### Container

The action runs as a Docker container:

```
ghcr.io/equinor/ai-platform-actions/outer-loop:latest
```

Built from `Dockerfile` using `astral/uv:python3.12-bookworm-slim` as the base image.

### Authentication

Two modes are supported for the MLFlow backend (`evidence-source: mlflow`, the default):

1. **Token-based** (recommended in GitHub Actions): pass `token` and `expires-on` from an upstream `azLogin` step. The token is wrapped in a `StaticTokenCredential` and used for all Azure SDK calls. This mode works with the `MLFlowProxyClient` backend.
2. **DefaultAzureCredential** (local development and AzureML backend): when `token` is omitted, or when using an `azureml://` tracking URI, the standard Azure credential chain is used. The `AzureMLBackend` always uses this path, resolving credentials from the environment variables set by `azLogin`.

The Evidently backend (`evidence-source: evidently`, `evaluate gate` / `compare candidates` only) does not use Azure credentials at all: `evidently-token` is sent verbatim as an `Authorization: Bearer` header on every request. It is required for an external `https://` gateway and not needed (and not read) for an in-cluster `http://*.svc.cluster.local` service — see [`validate_evidently_url`/`evidently_requires_token`](src/aip/outer/evidently_backend.py).

### MLFlow backends

| Input `mlflow-url` prefix | Backend | Auth |
|---------------------------|---------|------|
| `https://` or `http://` | `MLFlowProxyClient` — authenticated HTTP calls to the proxy REST API | Bearer token from `token`/`expires-on` or DefaultAzureCredential |
| `azureml://` | `AzureMLBackend` — converts URI to `https://` and calls the MLflow REST API directly; no `azureml-mlflow` SDK dependency | Bearer token via `AML_SCOPE` — same mechanism as proxy client, fully compatible with `token`/`expires-on` from `azLogin` |

### Evidently backend

| Input `evidently-url` | Backend | Auth |
|------------------------|---------|------|
| `https://` (external gateway) | `evidently_backend` — read-only calls to the Evidently UI REST API (report list and JSON snapshot download) | `evidently-token` sent as `Authorization: Bearer`; required |
| `http://*.svc.cluster.local` or loopback | Same client, in-cluster | No token required or sent |
