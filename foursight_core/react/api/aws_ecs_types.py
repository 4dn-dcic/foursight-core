import re
from typing import List, Optional
from .envs import Envs


KNOWN_TASK_DEFINITION_OR_SERVICE_MAP = {re.compile(key, re.IGNORECASE): value for key, value in {
    r"(.*deploy.*initial.*)|(.*initial.*deploy.*)": "deploy_initial",
    r"^(?!.*initial).*deploy.*$": "deploy",  # matches string containing 'deploy' but not 'initial'.
    r".*index.*": "indexer",
    r".*ingest.*": "ingester",
    r".*portal.*": "portal",
}.items()}.items()


def get_task_definition_type(task_definition_arn: str) -> Optional[str]:
    return _get_task_definition_or_service_type(task_definition_arn)


def get_service_type(service_arn: str) -> Optional[str]:
    return _get_task_definition_or_service_type(service_arn)


def _get_task_definition_or_service_type(task_definition_or_service_arn: str) -> Optional[str]:
    for pattern, task_definition_or_service_type in KNOWN_TASK_DEFINITION_OR_SERVICE_MAP:
        if pattern.match(task_definition_or_service_arn):
            return task_definition_or_service_type
    return None


def get_env_associated_with_cluster(cluster_arn: str, envs: Envs) -> Optional[dict]:
    if not isinstance(cluster_arn, str) or not isinstance(envs, Envs):
        return None
    return envs.get_associated_env(cluster_arn, for_cluster=True)


def get_cluster_associated_with_env(env: dict, envs: Envs, clusters: List[str]) -> Optional[str]:
    """
    Returns the one cluster (ARN) from the given list for the given environment, or None if there
    is no such cluster or more than one; never an arbitrary first match, and independent of order.

    For (AWS ECS) clusters (and services), as opposed to task definitions, the data env always
    runs on the green cluster and staging on the blue cluster, whichever env color is currently
    production. When any cluster is blue/green colored that role mapping is authoritative for a
    data/staging env: the name match below can match both clusters (each cluster name has the
    "blue-green" stack prefix plus its own color), so it is not consulted.
    Otherwise, e.g. for non-blue/green envs, the env name must be contained in exactly one cluster.
    """
    if not isinstance(env, dict) or not isinstance(envs, Envs) or not isinstance(clusters, list):
        return None
    if Envs._env_is_staging(env) or Envs._env_is_data(env):
        role_value_matches = Envs._value_is_blue if Envs._env_is_staging(env) else Envs._value_is_green
        if any(Envs._value_is_blue(cluster_arn) or Envs._value_is_green(cluster_arn) for cluster_arn in clusters):
            matches = [cluster_arn for cluster_arn in clusters if role_value_matches(cluster_arn)]
            return matches[0] if len(matches) == 1 else None
    matches = [cluster_arn for cluster_arn in clusters if envs._env_contained_within(env, cluster_arn)]
    return matches[0] if len(matches) == 1 else None
