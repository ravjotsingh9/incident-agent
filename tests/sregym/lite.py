"""The problems of SREGym Lite, in words for a person. The agent sees none of this."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Problem:
    name: str
    """The name in SREGym. It gives the fault away."""
    app: str
    fault: str

    @property
    def number(self) -> int:
        return PROBLEMS.index(self) + 1


HOTEL, SHOP, SOCIAL = "Hotel reservation", "Online shop", "Social network"

# The order of SREGym. `with_judge.py` compares the names with SREGym's own list.
PROBLEMS = (
    Problem("cronjob_sidecar_blocks_completion_hotel_reservation", HOTEL, "A sidecar never exits, so scheduled jobs pile up"),
    Problem("edge_request_filter_cpu_saturation", SHOP, "A slow pattern in a request filter uses all the CPU of the edge proxy"),
    Problem("network_policy_block", HOTEL, "A network policy cuts one service off"),
    Problem("env_variable_shadowing_astronomy_shop", SHOP, "A variable is set twice, and the wrong value wins"),
    Problem("mutating_webhook_resource_limits_social_network", SOCIAL, "An admission webhook rewrites the memory limits of new pods"),
    Problem("finalizer_deadlock_controller_hotel_reservation", HOTEL, "A controller lost the permission to finish a deletion"),
    Problem("kafka_poison_pill_hol_block", SHOP, "One unreadable message blocks a queue"),
    Problem("internal_traffic_policy_local_astronomy_shop", SHOP, "A service answers only callers on its own node"),
    Problem("service_dns_resolution_failure_social_network", SOCIAL, "The cluster's DNS denies that one service exists"),
    Problem("service_wrong_pod_selection_hotel_reservation", HOTEL, "A service also sends requests to the pods of another one"),
    Problem("namespace_memory_limit", HOTEL, "A quota rejects pods that do not declare their memory"),
    Problem("valkey_auth_disruption", SHOP, "The cache asks for a password that its clients do not have"),
    Problem("secret_rotation_stale_env_credentials_astronomy_shop", SHOP, "A password was changed, and a running service still uses the old one"),
    Problem("unschedulable_incorrect_port_assignment", SHOP, "Two faults at once: a wrong port, and a node that does not exist"),
    Problem("duplicate_pvc_mounts_social_network", SOCIAL, "Replicas on different nodes need the same disk"),
    Problem("rolling_update_misconfigured_social_network", SOCIAL, "An update stops every old pod before a new one is ready"),
    Problem("search_rate_retry_collapse_hotel_reservation", HOTEL, "Retries keep a service overloaded after a short burst"),
)
BY_NAME = {problem.name: problem for problem in PROBLEMS}
