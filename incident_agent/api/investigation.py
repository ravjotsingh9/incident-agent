"""Running one investigation, and the models and the environment that it uses."""

from typing import Any, Callable

from incident_agent.investigation.environment import UNTRUSTED_RULE, Environment, Look, service_environment
from incident_agent.investigation.investigation import SERVICE_NAME, InvestigationRuntime, local_task
from incident_agent.investigation.llm import ProviderFailed, RequestRateLimiter, RoleModels, count_tokens, live_models
from incident_agent.shared.config import ROLE_MODELS, missing_credentials
from incident_agent.shared.paths import live_capture_path
from incident_agent.tools.kubernetes.environment import KUBERNETES, kubernetes_environment

__all__ = [
    "KUBERNETES",
    "ROLE_MODELS",
    "SERVICE_NAME",
    "UNTRUSTED_RULE",
    "Environment",
    "InvestigationRuntime",
    "Look",
    "ProviderFailed",
    "RequestRateLimiter",
    "RoleModels",
    "count_tokens",
    "kubernetes_environment",
    "live_capture_path",
    "live_models",
    "local_task",
    "missing_credentials",
    "run_with_capture",
    "service_environment",
]


def run_with_capture(run: Callable[[], str], task: dict[str, Any], investigation_id: str) -> str:
    """Run one attempt and write its spans to `live_capture_path`. Without FreezeReplay, it runs and writes nothing."""
    from incident_agent.investigation.capture_file import run_with_capture as capture

    return capture(run, task, investigation_id)
