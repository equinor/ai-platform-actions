"""
Deploy operations for Inner Loop Action
"""
from datetime import datetime
from tempfile import TemporaryDirectory

from azure.ai.ml import (
    load_data,
    load_environment,
    load_component,
    load_feature_set,
    load_feature_store_entity,
    load_model,
    load_job,
    load_batch_endpoint,
    load_batch_deployment,
    load_online_endpoint,
    load_online_deployment,
)
from azure.ai.ml.entities import (
    CommandComponent,
    Component,
    CronTrigger,
    Data,
    Environment,
    BuildContext,
    JobSchedule,
    Model,
    ManagedOnlineEndpoint,
    ManagedOnlineDeployment,
    KubernetesOnlineEndpoint,
    KubernetesOnlineDeployment,
)
from azure.core.polling import LROPoller
import typer
from typing import Annotated, Any, Optional
from .util import (
    OutputCommand,
    get_workspace_client, 
    get_registry_client,
    github_output, 
    load_safe_tags,
    amlignore_preserved,
    empty_string_to_none,
    empty_string_to_none_int,
    load_online_endpoint_safe,
    load_online_deployment_safe,
)
import yaml
from pathlib import Path
from .arm import AssetClient, workspace_asset_id
from .getasset import next_int_version
import re

app = typer.Typer()

@app.command(cls=OutputCommand)
def data(
        subscription_id: Annotated[str, typer.Option("--subscription","-s")],
        resource_group: Annotated[str, typer.Option("--resource-group","-g")],
        workspace_name: Annotated[str, typer.Option("--workspace-name","-w")],
        filepath: str,
        token: Optional[str] = None,
        expires_on: Optional[int] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ]=None,
    ):
    """Deploy data asset to Azure ML workspace"""
    print(f"[deploy data] Deploying data asset")
    print(f"  Workspace: {workspace_name}")
    print(f"  Resource Group: {resource_group}")
    print(f"  Filepath: {filepath}")

    print("[deploy data] Creating workspace client")
    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=expires_on,
        storage_token=storage_token
    )

    print("[deploy data] Loading data configuration from file")
    data_asset: Data = load_data(source=filepath)
    if tags:
        if data_asset.tags:
            data_asset.tags.update(tags)
        else:
            data_asset.tags = tags

    # Due to data assets occasionally using non-integer versions,
    # derive the next integer version from existing workspace entries 
    # to keep updates deterministic.
    asset_client = AssetClient.for_workspace(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=expires_on,
    )
    data_asset.version = next_int_version(
        client=asset_client,
        kind="data",
        name=data_asset.name,
        subject="deploy data",
    )
    
    print("[deploy data] Creating or updating data asset")
    data_result = client.data.create_or_update(
        data=data_asset,
    )

    print(f"[deploy data] ✅ Data asset deployed successfully")
    print(f"  Name: {data_result.name}")
    print(f"  Version: {data_result.version}")
    print(f"  Resource ID: {data_result.id}")
    github_output({
        "reference":f"azureml:{data_result.name}:{data_result.version}",
        "version":data_result.version,
        "resource-id":data_result.id
    })

@app.command(cls=OutputCommand)
def environment(
        subscription_id: Annotated[str, typer.Option("--subscription","-s")],
        resource_group: Annotated[str, typer.Option("--resource-group","-g")],
        workspace_name: Annotated[str, typer.Option("--workspace-name","-w")],
        filepath: str,
        token: Optional[str] = None,
        expires_on: Optional[int] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ]=None,
    ):
    """Deploy environment to Azure ML workspace"""
    print(f"[deploy environment] Deploying environment")
    print(f"  Workspace: {workspace_name}")
    print(f"  Resource Group: {resource_group}")
    print(f"  Filepath: {filepath}")
    
    if filepath.startswith("azureml://registries/"):
        registry_ref = re.fullmatch(
            r"azureml://registries/([A-Za-z0-9][A-Za-z0-9_.-]*)"
            r"/environments/([A-Za-z0-9][A-Za-z0-9_.-]*)/(versions|labels)/([A-Za-z0-9][A-Za-z0-9_.-]*)",
            filepath,
        )
        if not registry_ref:
            raise typer.BadParameter(
                "Registry environment source must use azureml://registries/<registry>/environments/<name>/versions/<version> or /labels/<label>"
            )
        registry_name, source_name, reference_kind, source_version = registry_ref.groups()
        print(f"[deploy environment] Retrieving registry environment '{source_name}:{source_version}' from '{registry_name}'")
        registry_client = get_registry_client(
            registry_name=registry_name, token=token, expires_on=expires_on,
            storage_token=storage_token,
        )
        source_environment = registry_client.environments.get(
            name=source_name, **{"version" if reference_kind == "versions" else "label": source_version}
        )
        if source_environment.build:
            raise typer.BadParameter(
                "Registry environment has a Docker build context; copying registry build contexts into a workspace is not supported"
            )
        environment = Environment(
            name=source_environment.name,
            version=source_environment.version,
            image=source_environment.image,
            conda_file=source_environment.conda_file,
            description=source_environment.description,
            tags=dict(source_environment.tags or {}),
            properties=dict(source_environment.properties or {}),
            os_type=source_environment.os_type,
            inference_config=source_environment.inference_config,
        )
    else:
        print("[deploy environment] Loading environment configuration from file")
        environment = load_environment(source=filepath)
    if tags:
        if environment.tags:
            environment.tags.update(tags)
        else:
            environment.tags = tags  
    
    print("[deploy environment] Creating workspace client")
    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=expires_on,
        storage_token=storage_token
    )
   
    print("[deploy environment] Creating or updating environment")
    environment_result = client.environments.create_or_update(environment)
    
    print(f"[deploy environment] ✅ Environment deployed successfully")
    print(f"  Name: {environment_result.name}")
    print(f"  Version: {environment_result.version}")
    print(f"  Resource ID: {environment_result.id}")
    github_output({
        "reference":f"azureml:{environment_result.name}:{environment_result.version}",
        "version":environment_result.version,
        "resource-id":environment_result.id
    })


@app.command(cls=OutputCommand)
def component(
        subscription_id: Annotated[str, typer.Option("--subscription","-s")],
        resource_group: Annotated[str, typer.Option("--resource-group","-g")],
        workspace_name: Annotated[str, typer.Option("--workspace-name","-w")],
        filepath: str,
        token: Optional[str] = None,
        expires_on: Optional[int] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ]=None,
    ):
    """Deploy component to Azure ML workspace"""
    print(f"[deploy component] Deploying component")
    print(f"  Workspace: {workspace_name}")
    print(f"  Resource Group: {resource_group}")
    print(f"  Filepath: {filepath}")
    
    print("[deploy component] Loading component configuration from file")
    component = load_component(source=filepath)
    if tags:
        if component.tags:
            component.tags.update(tags)
        else:
            component.tags = tags

    cmd = component.command
    cmd = re.sub(r'\s*[\\]+\s*',' ', cmd)
    cmd = re.sub(r'\s*[\n]\s*', ' ', cmd)
    cmd = re.sub(r'\s+', ' ', cmd)
    cmd = cmd.strip()
    component.command = cmd

    print("[deploy component] Creating workspace client")
    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=expires_on,
        storage_token=storage_token
    )

    # Due to components being deployed has a "non-standard" version by default,
    # we need to get any existing ones, and update the version ourselves
    asset_client = AssetClient.for_workspace(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=expires_on,
    )
    latest_ws_version = next_int_version(
        client=asset_client,
        kind="component",
        name=component.name,
        subject="deploy component",
    )

    env_in_component = component.environment

    component.version = latest_ws_version
    component_result = client.components.create_or_update(
        component=component,
        version=latest_ws_version
    )
    
    print(f"[deploy component] ✅ Component deployed successfully")
    print(f"  Name: {component_result.name}")
    print(f"  Version: {component_result.version}")
    print(f"  Resource ID: {component_result.id}")
    github_output({
       "reference":f"azureml:{component_result.name}:{component_result.version}",
       "version":component_result.version,
       "resource-id":component_result.id
    })

@app.command(cls=OutputCommand)
def model(
        subscription_id: Annotated[str, typer.Option("--subscription","-s")],
        resource_group: Annotated[str, typer.Option("--resource-group","-g")],
        workspace_name: Annotated[str, typer.Option("--workspace-name","-w")],
        filepath: str,
        token: Optional[str] = None,
        expires_on: Optional[int] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ]=None,
        aml_token: Annotated[Optional[str], typer.Option("--aml-token", callback=empty_string_to_none)] = None,
    ):
    """Deploy model to Azure ML workspace"""
    print(f"[deploy model] Deploying model")
    print(f"  Workspace: {workspace_name}")
    print(f"  Resource Group: {resource_group}")
    print(f"  Filepath: {filepath}")

    print("[deploy model] Creating workspace client")
    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=expires_on,
        aml_token=aml_token,
        storage_token=storage_token
    )

    print("[deploy model] Loading model configuration from file")
    model = load_model(source=filepath)
    if tags:
        if model.tags:
            model.tags.update(tags)
        else:
            model.tags = tags

    source_path = model.path
    if isinstance(source_path, str) and source_path.startswith("azureml://registries/"):
        registry_ref = re.fullmatch(
            r"azureml://registries/([A-Za-z0-9][A-Za-z0-9_.-]*)"
            r"/models/([A-Za-z0-9][A-Za-z0-9_.-]*)/versions/([A-Za-z0-9][A-Za-z0-9_.-]*)",
            source_path,
        )
        if not registry_ref:
            raise typer.BadParameter(
                "Registry model path must use azureml://registries/<registry>/models/<name>/versions/<version>"
            )
        registry_name, source_name, source_version = registry_ref.groups()
        registry_client = get_registry_client(
            registry_name=registry_name,
            token=token,
            expires_on=expires_on,
            aml_token=aml_token,
            storage_token=storage_token,
        )
        print(f"[deploy model] Downloading registry model '{source_name}:{source_version}' from '{registry_name}'")
        with TemporaryDirectory(prefix="aip-registry-model-") as download_dir:
            registry_client.models.download(
                name=source_name, version=source_version, download_path=download_dir,
            )
            wrapper = Path(download_dir, source_name)
            artifacts = list(wrapper.iterdir()) if wrapper.is_dir() else []
            if len(artifacts) != 1:
                raise RuntimeError("Registry model download must contain exactly one artifact file or root folder")
            artifact = artifacts[0]
            if not artifact.is_file() and not any(path.is_file() for path in artifact.rglob("*")):
                raise RuntimeError("Registry model download contains no files")
            model.path = str(artifact.resolve())
            try:
                print(f"[deploy model] Registering downloaded artifact in workspace '{workspace_name}'")
                model_result = client.models.create_or_update(model)
            finally:
                model.path = source_path
    else:
        print("[deploy model] Creating or updating model")
        model_result = client.models.create_or_update(model)

    print(f"[deploy model] ✅ Model deployed successfully")
    print(f"  Name: {model_result.name}")
    print(f"  Version: {model_result.version}")
    print(f"  Resource ID: {model_result.id}")
    github_output({
        "reference":f"azureml:{model_result.name}:{model_result.version}",
        "version":model_result.version,
        "resource-id":model_result.id
    })

@app.command(cls=OutputCommand)
def job(
        subscription_id: Annotated[str, typer.Option("--subscription","-s")],
        resource_group: Annotated[str, typer.Option("--resource-group","-g")],
        workspace_name: Annotated[str, typer.Option("--workspace-name","-w")],
        filepath: str,
        token: Optional[str] = None,
        expires_on: Optional[int] = None,
        aml_token: Annotated[Optional[str], typer.Option("--aml-token", callback=empty_string_to_none)] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ]=None,
        experiment_name: Annotated[Optional[str], typer.Option("--experiment-name", callback=empty_string_to_none)] = None,
    ):
    """Submit job to Azure ML workspace.
    https://learn.microsoft.com/en-us/azure/machine-learning/reference-yaml-job-pipeline?view=azureml-api-2
    https://learn.microsoft.com/en-us/azure/machine-learning/reference-yaml-job-command?view=azureml-api-2
    https://learn.microsoft.com/en-us/azure/machine-learning/reference-yaml-job-sweep?view=azureml-api-2
    https://learn.microsoft.com/en-us/azure/machine-learning/reference-yaml-job-parallel?view=azureml-api-2
    """
    import json
    import os

    print(f"[deploy job] Submitting job")
    print(f"  Workspace: {workspace_name}")
    print(f"  Resource Group: {resource_group}")
    print(f"  Filepath: {filepath}")

    print("[deploy job] Creating workspace client")
    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=expires_on,
        aml_token=aml_token,
        storage_token=storage_token
    )

    print("[deploy job] Loading job configuration from file")
    job_config = load_job(source=filepath)
    if tags:
        if job_config.tags:
            job_config.tags.update(tags)
        else:
            job_config.tags = tags

    # US3 — Experiment tracking: override experiment name when supplied
    if experiment_name:
        job_config.experiment_name = experiment_name
        print(f"  Experiment: {experiment_name}")

    # US5 — Reproducibility: auto-tag with CI provenance from environment
    lineage_tags: dict[str, str] = {}
    git_sha = os.environ.get("GITHUB_SHA", "")
    git_ref = os.environ.get("GITHUB_REF_NAME", "")
    workflow_run_id = os.environ.get("GITHUB_RUN_ID", "")
    workflow_name = os.environ.get("GITHUB_WORKFLOW", "")
    if git_sha:
        lineage_tags["mlflow.source.git.commit"] = git_sha
    if git_ref:
        lineage_tags["mlflow.source.git.branch"] = git_ref
    if workflow_run_id:
        lineage_tags["github.run_id"] = workflow_run_id
    if workflow_name:
        lineage_tags["github.workflow"] = workflow_name
    if lineage_tags:
        if job_config.tags:
            job_config.tags.update(lineage_tags)
        else:
            job_config.tags = lineage_tags

    print("[deploy job] Submitting job to workspace")
    job_result = client.jobs.create_or_update(job_config)

    print(f"[deploy job] ✅ Job submitted successfully")
    print(f"  Name: {job_result.name}")
    print(f"  Status: {job_result.status}")
    print(f"  Resource ID: {job_result.id}")

    lineage_metadata = {
        "job_name": job_result.name,
        "experiment_name": getattr(job_result, "experiment_name", experiment_name or ""),
        "git_sha": git_sha,
        "git_branch": git_ref,
        "github_run_id": workflow_run_id,
        "github_workflow": workflow_name,
        "compute": str(getattr(job_config, "compute", "")),
    }

    github_output({
        "reference": f"azureml:{job_result.name}",
        "version": job_result.name,
        "resource-id": job_result.id,
        "lineage-metadata": json.dumps(lineage_metadata),
    })


@app.command(cls=OutputCommand)
def sweep_job(
        subscription_id: Annotated[str, typer.Option("--subscription","-s")],
        resource_group: Annotated[str, typer.Option("--resource-group","-g")],
        workspace_name: Annotated[str, typer.Option("--workspace-name","-w")],
        filepath: str,
        token: Optional[str] = None,
        expires_on: Optional[int] = None,
        aml_token: Annotated[Optional[str], typer.Option("--aml-token", callback=empty_string_to_none)] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
        experiment_name: Annotated[Optional[str], typer.Option("--experiment-name", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ]=None,
    ):
    """Submit a hyperparameter sweep job to Azure ML workspace (US4 — Hyperparameter Sweeps).

    Accepts an AzureML SweepJob YAML file. After submission, use 'waitfor sweep-job'
    to wait for completion and retrieve the best trial run ID.

    Reference: https://learn.microsoft.com/en-us/azure/machine-learning/reference-yaml-job-sweep?view=azureml-api-2
    """
    print(f"[deploy sweep-job] Submitting sweep job")
    print(f"  Workspace: {workspace_name}")
    print(f"  Resource Group: {resource_group}")
    print(f"  Filepath: {filepath}")

    print("[deploy sweep-job] Creating workspace client")
    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=expires_on,
        aml_token=aml_token,
        storage_token=storage_token
    )

    print("[deploy sweep-job] Loading sweep job configuration from file")
    job_config = load_job(source=filepath)

    if tags:
        if job_config.tags:
            job_config.tags.update(tags)
        else:
            job_config.tags = tags

    if experiment_name:
        job_config.experiment_name = experiment_name
        print(f"  Experiment: {experiment_name}")

    print("[deploy sweep-job] Submitting sweep job to workspace")
    job_result = client.jobs.create_or_update(job_config)

    print(f"[deploy sweep-job] ✅ Sweep job submitted successfully")
    print(f"  Name: {job_result.name}")
    print(f"  Status: {job_result.status}")
    print(f"  Resource ID: {job_result.id}")

    github_output({
        "reference": f"azureml:{job_result.name}",
        "version": job_result.name,
        "resource-id": job_result.id,
    })


def _feature_set_spec_folder(feature_set_config) -> Optional[Path]:
    """Resolve the spec folder the way azure-ai-ml does; None when the spec already lives in cloud storage."""
    specification = feature_set_config.specification
    if specification is None or not specification.path:
        raise typer.BadParameter(
            "Feature set YAML must set 'specification.path' to the folder holding FeatureSetSpec.yaml"
        )
    raw_path = str(specification.path)
    if "://" in raw_path:
        return None
    folder = Path(raw_path)
    if not folder.is_absolute():
        folder = Path(feature_set_config.base_path, folder).resolve()
    if not folder.is_dir():
        raise typer.BadParameter(f"Feature set spec folder '{folder}' does not exist")
    if not (folder / "FeatureSetSpec.yaml").is_file():
        raise typer.BadParameter(f"Feature set spec folder '{folder}' does not contain FeatureSetSpec.yaml")
    return folder


@app.command(cls=OutputCommand)
def feature_set(
        subscription_id: Annotated[str, typer.Option("--subscription","-s")],
        resource_group: Annotated[str, typer.Option("--resource-group","-g")],
        feature_store_name: Annotated[str, typer.Option("--feature-store-name","-f")],
        filepath: str,
        token: Optional[str] = None,
        expires_on: Optional[int] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ]=None,
    ):
    """Register a feature set with an Azure ML managed feature store.

    Uploads the local spec folder referenced by 'specification.path', then starts provisioning
    without waiting for it. Use 'waitfor feature-set' on the emitted reference to wait for completion.
    https://learn.microsoft.com/en-us/azure/machine-learning/reference-yaml-feature-set?view=azureml-api-2
    """
    print(f"[deploy feature-set] Deploying feature set")
    print(f"  Feature Store: {feature_store_name}")
    print(f"  Resource Group: {resource_group}")
    print(f"  Filepath: {filepath}")

    print("[deploy feature-set] Loading feature set configuration from file")
    feature_set_config = load_feature_set(source=filepath)
    if tags:
        if feature_set_config.tags:
            feature_set_config.tags.update(tags)
        else:
            feature_set_config.tags = tags

    spec_folder = _feature_set_spec_folder(feature_set_config)
    print(f"  Spec folder: {spec_folder or feature_set_config.specification.path}")
    print(f"  Entities: {', '.join(feature_set_config.entities or []) or 'none'}")
    print(f"  Stage: {feature_set_config.stage}")

    print("[deploy feature-set] Creating feature store client")
    # A feature store is a workspace of kind FeatureStore, so the workspace client addresses it.
    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=feature_store_name,
        token=token,
        expires_on=expires_on,
        storage_token=storage_token
    )

    # While feature set versions may be author-managed in the YAML,
    # there is a need to keep repeated deployments deterministic,
    # so override with a derived next integer version from the feature store.
    asset_client = AssetClient.for_workspace(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=feature_store_name,
        token=token,
        expires_on=expires_on,
    )
    feature_set_config.version = next_int_version(
        client=asset_client,
        kind="feature-set",
        name=feature_set_config.name,
        subject="deploy feature-set",
    )

    print("[deploy feature-set] Uploading spec folder and starting provisioning")
    with amlignore_preserved(spec_folder, subject="deploy feature-set"):
        client.feature_sets.begin_create_or_update(feature_set_config)

    resource_id = workspace_asset_id(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=feature_store_name,
        kind="feature-set",
        name=feature_set_config.name,
        version=feature_set_config.version,
    )

    print(f"[deploy feature-set] ✅ Feature set provisioning started")
    print(f"  Name: {feature_set_config.name}")
    print(f"  Version: {feature_set_config.version}")
    print(f"  Resource ID: {resource_id}")
    print(f"  Run 'waitfor feature-set' on the reference to wait for provisioning to complete.")

    github_output({
        "reference": f"azureml:{feature_set_config.name}:{feature_set_config.version}",
        "version": feature_set_config.version,
        "resource-id": resource_id,
    })


@app.command(cls=OutputCommand)
def feature_store_entity(
        subscription_id: Annotated[str, typer.Option("--subscription","-s")],
        resource_group: Annotated[str, typer.Option("--resource-group","-g")],
        feature_store_name: Annotated[str, typer.Option("--feature-store-name","-f")],
        filepath: str,
        token: Optional[str] = None,
        expires_on: Optional[int] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ]=None,
    ):
    """Register a feature store entity, defining the join keys that feature sets share.

    The version in the YAML is used as written, so that feature sets can pin a stable
    'azureml:<entity>:<version>' reference.
    https://learn.microsoft.com/en-us/azure/machine-learning/concept-top-level-entities-in-managed-feature-store?view=azureml-api-2
    """
    print(f"[deploy feature-store-entity] Deploying feature store entity")
    print(f"  Feature Store: {feature_store_name}")
    print(f"  Resource Group: {resource_group}")
    print(f"  Filepath: {filepath}")

    print("[deploy feature-store-entity] Loading entity configuration from file")
    entity = load_feature_store_entity(source=filepath)
    if tags:
        if entity.tags:
            entity.tags.update(tags)
        else:
            entity.tags = tags

    index_columns = ", ".join(f"{c.name}:{c.type}" for c in entity.index_columns or [])
    print(f"  Index columns: {index_columns or 'none'}")

    print("[deploy feature-store-entity] Creating feature store client")
    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=feature_store_name,
        token=token,
        expires_on=expires_on,
        storage_token=storage_token
    )

    print("[deploy feature-store-entity] Creating or updating feature store entity")
    result = client.feature_store_entities.begin_create_or_update(entity).result()

    print(f"[deploy feature-store-entity] ✅ Feature store entity deployed successfully")
    print(f"  Name: {result.name}")
    print(f"  Version: {result.version}")
    print(f"  Resource ID: {result.id}")

    github_output({
        "reference": f"azureml:{result.name}:{result.version}",
        "version": result.version,
        "resource-id": result.id,
    })


@app.command(cls=OutputCommand)
def online_endpoint(
        subscription_id: Annotated[str, typer.Option("--subscription", "-s")],
        resource_group: Annotated[str, typer.Option("--resource-group", "-g")],
        workspace_name: Annotated[str, typer.Option("--workspace-name", "-w")],
        filepath: str,
        token: Optional[str] = None,
        expires_on: Optional[int] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ] = None,
    ):
    """Deploy online endpoint to Azure ML workspace.
    https://learn.microsoft.com/en-us/azure/machine-learning/reference-yaml-endpoint-online?view=azureml-api-2
    """
    print(f"[deploy online-endpoint] Deploying online endpoint")
    print(f"  Workspace: {workspace_name}")
    print(f"  Resource Group: {resource_group}")
    print(f"  Filepath: {filepath}")

    print("[deploy online-endpoint] Creating workspace client")
    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=expires_on,
        storage_token=storage_token,
    )

    print("[deploy online-endpoint] Loading endpoint configuration from file")
    endpoint = load_online_endpoint_safe(source=filepath)
    is_kubernetes = isinstance(endpoint, KubernetesOnlineEndpoint)

    if is_kubernetes:
        print("  Type: KubernetesOnlineEndpoint")
        if not hasattr(endpoint, 'compute') or not endpoint.compute:
            raise typer.BadParameter("KubernetesOnlineEndpoint YAML must contain a 'compute' field")
        
        print(f"[deploy online-endpoint] Validating compute '{endpoint.compute}'")
        available_k8s_computes = [c.name for c in client.compute.list(compute_type="Kubernetes")]
        if endpoint.compute not in available_k8s_computes:
            raise typer.BadParameter(
                f"Compute '{endpoint.compute}' not found in available Kubernetes computes: {available_k8s_computes}"
            )
        print(f"  ✅ Compute '{endpoint.compute}' validated")
    else:
        print("  Type: ManagedOnlineEndpoint")

    if tags:
        if endpoint.tags:
            endpoint.tags.update(tags)
        else:
            endpoint.tags = tags

    print("[deploy online-endpoint] Creating or updating online endpoint")
    poller = client.online_endpoints.begin_create_or_update(endpoint)
    endpoint_result = poller.result()

    print(f"[deploy online-endpoint] ✅ Online endpoint deployed successfully")
    print(f"  Name: {endpoint_result.name}")
    print(f"  Provisioning State: {endpoint_result.provisioning_state}")
    print(f"  Scoring URI: {endpoint_result.scoring_uri}")
    print(f"  Resource ID: {endpoint_result.id}")
    github_output({
        "reference": f"azureml:{endpoint_result.name}",
        "version": endpoint_result.name,
        "resource-id": endpoint_result.id,
    })


@app.command(cls=OutputCommand)
def online_deployment(
        subscription_id: Annotated[str, typer.Option("--subscription", "-s")],
        resource_group: Annotated[str, typer.Option("--resource-group", "-g")],
        workspace_name: Annotated[str, typer.Option("--workspace-name", "-w")],
        filepath: str,
        traffic_allocation: Annotated[
            Optional[str],
            typer.Option("--traffic-allocation", "-t", help="Traffic percentage to allocate to this deployment (0-100)", callback=empty_string_to_none_int)
        ] = None,
        token: Optional[str] = None,
        expires_on: Optional[int] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ] = None,
    ):
    """Deploy online deployment to Azure ML workspace.
    https://learn.microsoft.com/en-us/azure/machine-learning/reference-yaml-deployment-managed-online?view=azureml-api-2
    """
    print("[deploy online-deployment] Loading deployment configuration from file")
    deployment = load_online_deployment_safe(source=filepath)
    endpoint_name = deployment.endpoint_name
    if not endpoint_name:
        raise typer.BadParameter("Deployment YAML must contain 'endpoint_name' field")

    is_kubernetes = isinstance(deployment, KubernetesOnlineDeployment)

    print(f"[deploy online-deployment] Deploying online deployment")
    print(f"  Workspace: {workspace_name}")
    print(f"  Resource Group: {resource_group}")
    print(f"  Endpoint: {endpoint_name}")
    print(f"  Deployment: {deployment.name}")
    print(f"  Filepath: {filepath}")
    print(f"  Type: {'KubernetesOnlineDeployment' if is_kubernetes else 'ManagedOnlineDeployment'}")
    if traffic_allocation is not None:
        print(f"  Traffic Allocation: {traffic_allocation}%")

    print("[deploy online-deployment] Creating workspace client")
    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=expires_on,
        storage_token=storage_token,
    )

    if is_kubernetes:
        print(f"[deploy online-deployment] Validating Kubernetes deployment configuration")
        if not hasattr(deployment, 'resources') or not deployment.resources:
            raise typer.BadParameter(
                "KubernetesOnlineDeployment YAML must contain a 'resources' field with 'requests' and 'limits'"
            )
        resources = deployment.resources
        if not hasattr(resources, 'requests') or not resources.requests:
            raise typer.BadParameter("KubernetesOnlineDeployment 'resources' must contain 'requests'")
        if not hasattr(resources, 'limits') or not resources.limits:
            raise typer.BadParameter("KubernetesOnlineDeployment 'resources' must contain 'limits'")
        
        for section_name, section in [('requests', resources.requests), ('limits', resources.limits)]:
            if not hasattr(section, 'cpu') or not section.cpu:
                raise typer.BadParameter(f"KubernetesOnlineDeployment 'resources.{section_name}' must contain 'cpu'")
            if not hasattr(section, 'memory') or not section.memory:
                raise typer.BadParameter(f"KubernetesOnlineDeployment 'resources.{section_name}' must contain 'memory'")
        print(f"  ✅ Resources validated")

        print(f"[deploy online-deployment] Validating endpoint type for Kubernetes deployment")
        endpoint = client.online_endpoints.get(name=endpoint_name)
        if not isinstance(endpoint, KubernetesOnlineEndpoint):
            raise typer.BadParameter(
                f"KubernetesOnlineDeployment requires a KubernetesOnlineEndpoint, but endpoint '{endpoint_name}' is not a Kubernetes endpoint"
            )
        print(f"  ✅ Endpoint '{endpoint_name}' is a Kubernetes endpoint")

    if traffic_allocation is not None and (traffic_allocation < 0 or traffic_allocation > 100):
        raise typer.BadParameter(f"Traffic allocation must be between 0 and 100, got {traffic_allocation}")

    if tags:
        if deployment.tags:
            deployment.tags.update(tags)
        else:
            deployment.tags = tags

    print("[deploy online-deployment] Creating or updating online deployment")
    poller = client.online_deployments.begin_create_or_update(deployment)
    deployment_result = poller.result()

    if traffic_allocation is not None:
        endpoint = client.online_endpoints.get(name=endpoint_name)
        existing_deployments = list(client.online_deployments.list(endpoint_name=endpoint_name))
        other_deployments = [d for d in existing_deployments if d.name != deployment_result.name]

        if other_deployments:
            print(f"[deploy online-deployment] Updating endpoint traffic allocation")
            remainder = 100 - traffic_allocation
            current_traffic = endpoint.traffic or {}
            other_total = sum(current_traffic.get(d.name, 0) for d in other_deployments)

            new_traffic = {deployment_result.name: traffic_allocation}
            if other_total > 0:
                for d in other_deployments:
                    old_share = current_traffic.get(d.name, 0)
                    new_traffic[d.name] = round(old_share * remainder / other_total)
            else:
                share_per_deployment = remainder // len(other_deployments)
                leftover = remainder - share_per_deployment * len(other_deployments)
                for i, d in enumerate(other_deployments):
                    new_traffic[d.name] = share_per_deployment + (1 if i < leftover else 0)

            endpoint.traffic = new_traffic
            poller = client.online_endpoints.begin_create_or_update(endpoint)
            poller.result()
            print(f"  Traffic updated: {endpoint.traffic}")

    print(f"[deploy online-deployment] ✅ Online deployment deployed successfully")
    print(f"  Name: {deployment_result.name}")
    print(f"  Endpoint: {deployment_result.endpoint_name}")
    print(f"  Provisioning State: {deployment_result.provisioning_state}")
    print(f"  Resource ID: {deployment_result.id}")
    github_output({
        "reference": f"azureml:{endpoint_name}/deployments/{deployment_result.name}",
        "version": deployment_result.name,
        "resource-id": deployment_result.id,
    })


@app.command(cls=OutputCommand)
def batch_endpoint(
        subscription_id: Annotated[str, typer.Option("--subscription", "-s")],
        resource_group: Annotated[str, typer.Option("--resource-group", "-g")],
        workspace_name: Annotated[str, typer.Option("--workspace-name", "-w")],
        filepath: str,
        token: Optional[str] = None,
        expires_on: Annotated[Optional[str], typer.Option("--expires-on", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ] = None,
        aml_token: Annotated[Optional[str], typer.Option("--aml-token", callback=empty_string_to_none)] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
    ):
    """Create or update an Azure ML batch endpoint from a YAML definition."""
    print(f"[deploy batch-endpoint] Loading endpoint configuration from {filepath}")
    endpoint = load_batch_endpoint(source=filepath)
    if tags:
        endpoint.tags = {**(endpoint.tags or {}), **tags}

    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=int(expires_on) if expires_on else None,
        aml_token=aml_token,
        storage_token=storage_token,
    )
    result = client.batch_endpoints.begin_create_or_update(endpoint).result()

    print(f"[deploy batch-endpoint] Batch endpoint '{result.name}' is ready")
    github_output({
        "reference": f"azureml:{result.name}",
        "version": result.name,
        "resource-id": result.id or "",
    })


@app.command(cls=OutputCommand)
def batch_deployment(
        subscription_id: Annotated[str, typer.Option("--subscription", "-s")],
        resource_group: Annotated[str, typer.Option("--resource-group", "-g")],
        workspace_name: Annotated[str, typer.Option("--workspace-name", "-w")],
        filepath: str,
        token: Optional[str] = None,
        expires_on: Annotated[Optional[str], typer.Option("--expires-on", callback=empty_string_to_none)] = None,
        tags: Annotated[
            Optional[str],
            typer.Option(help="Tags in the config file to use", callback=load_safe_tags),
        ] = None,
        aml_token: Annotated[Optional[str], typer.Option("--aml-token", callback=empty_string_to_none)] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
    ):
    """Create or update a versioned Azure ML batch deployment from YAML."""
    print(f"[deploy batch-deployment] Loading deployment configuration from {filepath}")
    deployment = load_batch_deployment(source=filepath)
    if not deployment.endpoint_name:
        raise typer.BadParameter("Batch deployment YAML must contain 'endpoint_name'")
    if tags:
        deployment.tags = {**(deployment.tags or {}), **tags}

    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=int(expires_on) if expires_on else None,
        aml_token=aml_token,
        storage_token=storage_token,
    )
    result = client.batch_deployments.begin_create_or_update(deployment).result()

    print(
        f"[deploy batch-deployment] Batch deployment '{result.name}' "
        f"on endpoint '{result.endpoint_name}' is ready"
    )
    github_output({
        "reference": f"azureml:{result.endpoint_name}/deployments/{result.name}",
        "version": result.name,
        "resource-id": result.id or "",
    })



@app.command(cls=OutputCommand)
def schedule(
        subscription_id: Annotated[str, typer.Option("--subscription", "-s")],
        resource_group: Annotated[str, typer.Option("--resource-group", "-g")],
        workspace_name: Annotated[str, typer.Option("--workspace-name", "-w")],
    job_ref: str,
    schedule_name: Annotated[str, typer.Option("--schedule-name")],
    cron_expression: Annotated[str, typer.Option("--cron-expression")],
        time_zone: Annotated[Optional[str], typer.Option("--time-zone", )] = "UTC",
        token: Optional[str] = None,
        expires_on: Optional[int] = None,
        storage_token: Annotated[Optional[str], typer.Option("--storage-token", callback=empty_string_to_none)] = None,
):
    print(f"[deploy schedule] Deploying Schedule")
    print(f"  Workspace: {workspace_name}")
    print(f"  Resource Group: {resource_group}")
    print(f"  Job Reference: {job_ref}")
    print(f"  Schedule Name: {schedule_name}")
    print(f"  CRON Expression: {cron_expression}")
    print(f"  Time Zone: {time_zone}")

    print("[deploy schedule] Creating workspace client")
    client = get_workspace_client(
        subscription_id=subscription_id,
        resource_group=resource_group,
        workspace_name=workspace_name,
        token=token,
        expires_on=expires_on,
        storage_token=storage_token,
    )

    print("[deploy schedule] Instantiating Schedule")

    cron_trigger = CronTrigger(
        expression=cron_expression,
        start_time=datetime.now(),
        time_zone=time_zone,
    )

    job_schedule = JobSchedule(
        name=schedule_name, trigger=cron_trigger, create_job=job_ref
    )
    
    print("[deploy schedule] Submitting Schedule")

    result = client.schedules.begin_create_or_update(job_schedule).result()

    print(f"[deploy schedule] ✅ Schedule deployed successfully")
    print(f"  Name: {result.name}")
    print(f"  Resource ID: {result.id}")
    github_output({
        "reference": "",
        "version": result.name,
        "resource-id": result.id,
    })

if __name__ == "__main__":
    app()
