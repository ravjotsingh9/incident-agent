"""The system that the agent investigates and repairs, as data.

INCIDENT_SYSTEM names it, for example `my_package.system:SYSTEM`. Without that setting the agent
has the alert and what the telemetry addresses answer. It knows no service, no playbook, and no allowed action.
"""

from __future__ import annotations

import importlib
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, TypeGuard

UNKNOWN_CAUSE = "unknown"
SETTING = "INCIDENT_SYSTEM"
# An alert can keep firing for two minutes after a service is healthy: one until the next scrape and one until the
# next rule evaluation, with the defaults of Prometheus. That leaves three minutes for the rollout itself.
SETTLE_SECONDS = 300.0


# A namespace as Kubernetes allows it.
_NAMESPACE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class ConfigurationError(RuntimeError):
    """A setting has a value that cannot be used. The message names the setting."""


@dataclass(frozen=True)
class KnownAlert:
    """An alert with a prepared task. Any other alert keeps its own text."""

    task_id: str
    service: str
    alert_name: str
    metric: str
    threshold: str


@dataclass(frozen=True)
class Action:
    # What the operator reads before an approval. `{service}` is replaced.
    effect: str
    # The service that the action really touches, for blast radius. Empty means the one it is requested for.
    target: str = ""
    # The longest wait for healthy services after this action. Then it is undone. 0 checks once.
    settle_seconds: float = SETTLE_SECONDS

    def __post_init__(self) -> None:
        if not math.isfinite(self.settle_seconds) or self.settle_seconds < 0:
            raise ValueError(f"settle_seconds must be a number of 0 or more, got {self.settle_seconds!r}")


@dataclass(frozen=True)
class Playbook:
    """An action and the service it is requested for."""

    action: str
    service: str


@dataclass(frozen=True)
class FollowUp:
    """A second action that belongs to a repair. It runs when `needed_when_false` is false in its service's health."""

    after: Playbook
    run: Playbook
    needed_when_false: str


@dataclass(frozen=True)
class System:
    """Data only. The code that changes a system reaches the agent through the remediator."""

    name: str = "unconfigured"
    services: tuple[str, ...] = ()
    # (service, what it depends on, kind). Blast radius follows these, also through other services.
    dependencies: tuple[tuple[str, str, str], ...] = ()
    notes: tuple[Mapping[str, str], ...] = ()
    # Alert fingerprint -> the alert. An alert also matches by its name, and its task then names the service given here.
    known_alerts: Mapping[str, KnownAlert] = field(default_factory=dict)
    # Empty stores every cause as `unknown`, which selects no playbook.
    cause_categories: tuple[str, ...] = ()
    actions: Mapping[str, Action] = field(default_factory=dict)
    # (service at fault, cause category) -> the repair.
    playbooks: Mapping[tuple[str, str], Playbook] = field(default_factory=dict)
    follow_ups: tuple[FollowUp, ...] = ()
    # Every one must be healthy before a repair counts. None listed means no repair ever counts.
    health_services: tuple[str, ...] = ()
    # An `investigation.environment.Environment`. None uses the one for services over HTTP.
    environment: Optional[Any] = None
    # `module:function` that builds a scripted model for runs without a live one.
    scripted_model: str = ""
    # `module:function` that returns the telemetry records of an offline run: metrics by service name, then
    # `logs`, `exceptions`, and `changes` as lists, and `commits` by sha.
    offline_records: str = ""
    # Toolset name -> how its tools reach their servers, such as a `TelemetryProfile` for `telemetry-mcp`.
    connections: Mapping[str, Any] = field(default_factory=dict)
    # The Kubernetes namespace that every playbook is for. A diagnosis of a cluster in another one, or without one,
    # selects no playbook. Empty for a system that is no cluster.
    playbook_namespace: str = ""

    def __post_init__(self) -> None:
        named = [*self.playbooks.values(), *(part for item in self.follow_ups for part in (item.after, item.run))]
        unknown = sorted({item.action for item in named} - set(self.actions))
        if unknown:
            raise ValueError(f"system {self.name} has no action {', '.join(unknown)}")
        if self.playbook_namespace and not is_namespace(self.playbook_namespace):
            raise ValueError(f"system {self.name} has the playbook_namespace {self.playbook_namespace!r}, which is not the name of one namespace")
        if self.playbooks and getattr(self.environment, "namespaces_read", None) and not self.playbook_namespace:
            raise ValueError(f"system {self.name} has playbooks for a cluster, so it needs a playbook_namespace")


def load_object(name: str, setting: str) -> Any:
    """Import `module:object`. The error names the setting that holds the name."""
    module, _, attribute = name.partition(":")
    if not module or not attribute:
        raise ConfigurationError(f"{setting} must be module:object, got {name!r}")
    try:
        return getattr(importlib.import_module(module), attribute)
    except (ImportError, AttributeError) as exc:
        raise ConfigurationError(f"{setting} names {name!r}, which cannot be loaded: {exc}") from exc


def load_system(name: Optional[str] = None) -> System:
    """The configured system, or an empty one without a setting."""
    chosen = (os.environ.get(SETTING) or "" if name is None else name).strip()
    if not chosen:
        return System()
    found = load_object(chosen, SETTING)
    if not isinstance(found, System):
        raise ConfigurationError(f"{SETTING} names {chosen!r}, which is not a System")
    return found


def is_namespace(name: Any) -> TypeGuard[str]:
    """Whether this names one namespace. To the cluster tools, `all` means every one."""
    return isinstance(name, str) and name != "all" and _NAMESPACE.fullmatch(name) is not None


def namespace_objection(system: System, investigation: Mapping[str, Any]) -> str:
    """Why the namespace of a diagnosis allows no repair, or an empty string.

    `deployment/web` exists in staging and in production, and a repair in the wrong one would look like a success.
    """
    detail = investigation.get("diagnosis_detail")
    detail = detail if isinstance(detail, dict) else {}
    if not system.playbook_namespace and "namespace" not in detail:
        return ""
    found = str(detail.get("namespace") or "")
    if found and found == system.playbook_namespace:
        return ""
    return f"the fault is in namespace {found or 'unknown'}, and the playbooks are for {system.playbook_namespace or 'none'}"


def playbook_for(system: System, investigation: Mapping[str, Any]) -> Optional[Playbook]:
    """The repair for a diagnosis, or None when there is no playbook.

    It reads only the verified diagnosis, never the state of the system.
    """
    detail = investigation.get("diagnosis_detail") or {}
    if not isinstance(detail, dict) or namespace_objection(system, investigation):
        return None
    return system.playbooks.get((str(detail.get("service") or ""), str(detail.get("cause_category") or "")))


def action_target(system: System, action: str, service: str) -> str:
    known = system.actions.get(action)
    return known.target if known and known.target else service


def settle_seconds(system: System, action: str) -> float:
    known = system.actions.get(action)
    return known.settle_seconds if known else SETTLE_SECONDS


def expected_effect(system: System, action: str, service: str) -> str:
    known = system.actions.get(action)
    return known.effect.format(service=service) if known else "No recorded effect."
