"""Allowlisted, policy-gated local remediation executor.

An action moves through the transitions in `storage.model.ACTION_TRANSITIONS`. Each move is a
conditional update, so an action executes at most once.
"""

from __future__ import annotations

import logging
import math
import reprlib
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, NoReturn, Optional, Protocol, Sequence

from incident_agent.shared.paths import policy_path
from incident_agent.shared.system import ConfigurationError, FollowUp, Playbook, System, action_target, load_system, namespace_objection, settle_seconds
from incident_agent.shared.tracing import client_span
from incident_agent.shared.yamlutil import parse_simple_yaml
from incident_agent.storage.model import TERMINAL_ACTION_STATUSES, new_id
from incident_agent.storage.store import Store

LOG = logging.getLogger(__name__)
CHECK_NAMES = (
    "supported_verdict",
    "confidence_and_evidence",
    "allowlist",
    "blast_radius",
    "cooldown",
    "mode",
)
REQUEST_MODES = frozenset({"dry-run", "human-approval", "auto-remediate"})
UNFINISHED_STATUSES = ("executing", "verifying_health")
EXECUTION_MODES = frozenset({"human-approval", "auto-remediate"})
POLICY_KEYS = ("mode", "confidence_floor", "cooldown_seconds", "blast_radius", "allowlist")
# Between two health checks while a repair takes effect.
HEALTH_POLL_SECONDS = 1.0
# Holds the claims of this process. A restarted one is another owner, so it waits for them to expire.
PROCESS_OWNER = new_id("remediator")
CLAIM_SECONDS = 30.0
# How often a repair of one investigation may fail to start. Then the investigation is closed.
START_ATTEMPTS = 5


class StateDriver(Protocol):
    """Changes the running system for one allowlisted action.

    For a system with a `playbook_namespace`, `apply` also gets that as the keyword `namespace`. A driver
    that does not take it changes nothing there.
    """

    def apply(
        self, action: str, service: str, before: Optional[Callable[[list[list[Any]]], None]] = None
    ) -> list[list[Any]]:
        """Return the prior values that `restore` needs. `before` gets them first, and may refuse.

        It may return before the change has taken effect. The executor then waits for healthy services.
        """

    def restore(self, prior: list[list[Any]]) -> None: ...


class HealthProbe(Protocol):
    """Reads service health. `recovered` decides what the answer means.

    The answer holds one entry for each service. It must say `healthy` for every health service of the
    system. `alerts` lists what fires. After a change it is asked every second, until the services are healthy
    or the `settle_seconds` of the action end. Then the action is rolled back. A check that raises counts as an
    answer without evidence, so it is asked again too.
    """

    def check(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class RemediationLocks:
    """Shared by every executor that works on one store and one system.

    Decisions are serialized, so each cooldown check sees the decision before it. Execution
    has its own lock, so an approval does not wait for another action's health check.
    """

    decision: Any = field(default_factory=threading.RLock)
    execution: Any = field(default_factory=threading.RLock)


class ActionConflict(RuntimeError):
    """The action is not in a state that allows this decision."""


class RemediatorStopping(RuntimeError):
    """The process ends while an action waits for health. The next start resumes the action."""

# For errors. A few nested aliases in a policy can stand for a value of any size.
_SHORT = reprlib.Repr(maxlevel=1)


def load_policy(path: Optional[Path] = None, system: Optional[System] = None) -> dict[str, Any]:
    """The checked policy file. A file without an allowlist allows every action of the system.

    Raises ConfigurationError, which names the key, for anything it does not understand: a key that
    is ignored would let its default apply, and the default can allow more than the operator wrote.
    """
    path = Path(path) if path is not None else policy_path()
    try:
        payload = parse_simple_yaml(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise ConfigurationError(f"{path.name} cannot be read: {exc}") from exc
    try:
        return _checked_policy(payload, system)
    except ValueError as exc:
        raise ConfigurationError(f"{path.name}: {exc}") from None


def _checked_policy(payload: dict[str, Any], system: Optional[System]) -> dict[str, Any]:
    for key in payload:
        if key not in POLICY_KEYS:
            raise ValueError(f"unknown key {_SHORT.repr(key)}; known: {', '.join(POLICY_KEYS)}")
    mode = payload.get("mode", "dry-run")
    if not isinstance(mode, str) or mode not in REQUEST_MODES:
        raise ValueError(f"mode must be one of {', '.join(sorted(REQUEST_MODES))}, got {_SHORT.repr(mode)}")
    radius = _policy_number(payload, "blast_radius", 1)
    if not radius.is_integer():
        raise ValueError(f"blast_radius must be a whole number, got {radius}")
    return {
        "mode": mode,
        "confidence_floor": _policy_number(payload, "confidence_floor", 0.7, most=1),
        "cooldown_seconds": _policy_number(payload, "cooldown_seconds", 30),
        "blast_radius": int(radius),
        "allowlist": _listed_actions(payload["allowlist"])
        if "allowlist" in payload
        else sorted((system or load_system()).actions),
    }


def _policy_number(payload: dict[str, Any], key: str, default: float, most: float = math.inf) -> float:
    value = payload.get(key, default)
    try:
        # A number in quotes is text, and it counts too. `float` would also take true, as 1.
        number = math.nan if isinstance(value, bool) else float(value)
    except (TypeError, ValueError, OverflowError):
        number = math.nan
    if not math.isfinite(number) or not 0 <= number <= most:
        wanted = "of 0 or more" if most == math.inf else f"from 0 to {most}"
        raise ValueError(f"{key} must be a number {wanted}, got {_SHORT.repr(value)}")
    return number


def _listed_actions(listed: Any) -> list[str]:
    # A key without a value is None. It must not count as a missing key, which allows every action.
    if listed is None:
        return []
    if not isinstance(listed, list) or not all(isinstance(name, str) and name for name in listed):
        raise ValueError(f"allowlist must be a list of action names, got {_SHORT.repr(listed)}")
    return listed


def policy_allowlist(policy: dict[str, Any]) -> set[str]:
    listed = policy.get("allowlist") or []
    return {str(item) for item in listed if str(item)}


def status_body(investigation_id: str, service: str, status: str, **details: Any) -> dict[str, Any]:
    """The body of a remediation notification. It says which investigation and service it is about."""
    return {"investigation_id": investigation_id, "service": service, "status": status, **details}


def notify_status(store: Store, investigation_id: str, service: str, status: str, **details: Any) -> None:
    body = status_body(investigation_id, service, status, **details)
    store.enqueue_notification(investigation_id, "remediation_status", body)


class RemediationExecutor:
    def __init__(
        self,
        store: Store,
        driver: StateDriver,
        health: HealthProbe,
        identity: str = "remediator",
        policy_path: Optional[Path] = None,
        locks: Optional[RemediationLocks] = None,
        owner: str = PROCESS_OWNER,
        system: Optional[System] = None,
    ) -> None:
        self.system = system or load_system()
        self.store = store
        self.driver = driver
        self.health = health
        self.locks = locks or RemediationLocks()
        self.identity = identity
        self.owner = owner
        self.policy_path = policy_path
        # Set when the process ends. `serve_remediator` replaces it with its own.
        self.stopping = threading.Event()
        # Empty until a request or an approval reads the file. Deny and resume work without a valid one.
        self.policy: dict[str, Any] = {}

    # Decisions ---------------------------------------------------------------

    def request(
        self,
        investigation: dict[str, Any],
        action: str,
        service: str,
        actor: str = "remediator",
    ) -> dict[str, Any]:
        """Evaluate policy, then plan, block, wait for approval, or execute."""
        self._require_identity(investigation.get("id"))
        with self.locks.decision:
            # Read here, so a decision that waited for another one uses the policy as it is now.
            policy = self.policy = load_policy(self.policy_path, self.system)
            mode = str(self.policy.get("mode") or "")
            checks = self._evaluate(investigation, action, service, mode, REQUEST_MODES)
            record = self.store.create_action(
                {
                    "id": new_id("act"),
                    "investigation_id": investigation["id"],
                    "mode": mode,
                    "action": action,
                    "service": service,
                },
                checks,
                claim=(self.owner, CLAIM_SECONDS),
            )
            if record is None:
                raise ActionConflict(f"investigation {investigation['id']} already has an action")
            self.store.audit(
                actor, "policy_evaluated", {"action": action, "mode": mode, "checks": checks}, investigation["id"]
            )
            failed = _first_failure(checks)
            if failed:
                record = self._block(record, "requested", failed, actor)
            elif mode == "dry-run":
                record = self._move(record, "requested", "planned", close=self._closing(record, "planned"))
            elif mode == "human-approval":
                record = self._move(record, "requested", "awaiting_approval")
                self.store.update_investigation(investigation["id"], status="awaiting_approval")
                self._notify(record, "awaiting_approval")
            else:
                record = self._move(record, "requested", "executing", claim=True, executed_at=time.time())
                self.store.update_investigation(investigation["id"], status="remediating")
        if record["status"] == "executing":
            return {**self.execute(record, actor, policy), "checks": checks}
        return {"action": record, "checks": checks}

    def supersede(self, action: dict[str, Any]) -> bool:
        """Set aside an undecided action, so a retry can create another. False while its remediator may still decide."""
        fields: dict[str, Any] = {"reason": "superseded by a retry", "superseded": True}
        held = (self.owner, CLAIM_SECONDS)
        return self.store.transition_action(action["id"], "requested", "blocked", claim=held, **fields) is not None

    def approve(self, action_id: str, actor: str) -> dict[str, Any]:
        """Claim an awaiting action for execution. The caller then runs `execute`."""
        action = self._awaiting(action_id, "approve", actor)
        investigation = self.store.get_investigation(action["investigation_id"]) or {}
        approval = {"actor": actor, "decision": "approve"}
        with self.locks.decision:
            self.policy = load_policy(self.policy_path, self.system)
            checks = self._evaluate(
                investigation,
                action["action"],
                action["service"],
                str(self.policy.get("mode") or ""),
                EXECUTION_MODES,
                exclude_action_id=action_id,
            )
            failed = _first_failure(checks)
            if failed:
                blocked = self._block(action, "awaiting_approval", failed, actor, approval)
                self.store.save_policy_checks(action_id, checks, stage="execution")
                return {"action": blocked, "checks": checks}
            claimed = self._decide(
                action, "executing", approval, actor, claim=(self.owner, CLAIM_SECONDS), executed_at=time.time()
            )
        self.store.save_policy_checks(action_id, checks, stage="execution")
        self.store.audit(
            actor, "approval", {"decision": "approve", "action_id": action_id}, action["investigation_id"]
        )
        self.store.update_investigation(action["investigation_id"], status="remediating")
        self._notify(claimed, "executing")
        return {"action": claimed, "checks": checks}

    def deny(self, action_id: str, actor: str) -> dict[str, Any]:
        action = self._awaiting(action_id, "deny", actor)
        closing = self._closing(action, "denied")
        denied = self._decide(action, "denied", {"actor": actor, "decision": "deny"}, actor, close=closing)
        self.store.audit(actor, "approval", {"decision": "deny", "action_id": action_id}, action["investigation_id"])
        return {"action": denied}

    def _awaiting(self, action_id: str, decision: str, actor: str) -> dict[str, Any]:
        self._require_identity(None)
        action = self.store.get_action(action_id)
        if action is None:
            raise KeyError(action_id)
        if action["status"] != "awaiting_approval":
            self._refuse(action, decision, actor)
        return action

    def _decide(
        self, action: dict[str, Any], status: str, approval: dict[str, str], actor: str, **fields: Any
    ) -> dict[str, Any]:
        updated = self.store.transition_action(
            action["id"], "awaiting_approval", status, approval=approval, **fields
        )
        if updated is None:
            self._refuse(self.store.get_action(action["id"]) or action, approval["decision"], actor)
        return updated

    def _refuse(self, action: dict[str, Any], decision: str, actor: str) -> NoReturn:
        self.store.audit(
            actor,
            "approval_refused",
            {"decision": decision, "action_id": action["id"], "status": action["status"]},
            action["investigation_id"],
        )
        raise ActionConflict(f"action is {action['status']}, not awaiting approval")

    def _require_identity(self, investigation_id: Optional[str]) -> None:
        if self.identity == "remediator":
            return
        self.store.audit(
            self.identity,
            "remediation_denied",
            {"reason": "investigation credentials cannot call the executor"},
            investigation_id,
        )
        raise PermissionError("investigation credentials cannot call the executor")

    # Execution ---------------------------------------------------------------

    def execute(
        self, action: dict[str, Any], actor: str = "remediator", policy: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Run an action that this caller already moved to `executing`, then verify health.

        One policy holds for the whole execution, also when a later decision reloads it.
        """
        if policy is None:
            with self.locks.decision:
                policy = self.policy = self.policy or load_policy(self.policy_path, self.system)
        with self._claimed(action["id"]), self.locks.execution:
            return self._execute(action, actor, policy)

    @contextmanager
    def _claimed(self, action_id: str) -> Iterator[dict[str, Any]]:
        """Hold the claim of an action while this process works on it. Yields the stored action."""
        action = self.store.claim_action(action_id, self.owner, CLAIM_SECONDS)
        if action is None:
            raise ActionConflict(f"action {action_id} is finished or claimed by another remediator")
        done = threading.Event()
        threading.Thread(target=self._renew, args=(action_id, done), name=f"claim-{action_id}", daemon=True).start()
        try:
            yield action
        finally:
            done.set()
            try:
                self.store.release_action(action_id, self.owner)
            except Exception as exc:  # noqa: BLE001 - an unreleased claim expires
                LOG.warning("claim release error: %s", type(exc).__name__)

    def _renew(self, action_id: str, done: threading.Event) -> None:
        while not done.wait(CLAIM_SECONDS / 3):
            try:
                if self.store.claim_action(action_id, self.owner, CLAIM_SECONDS) is None:
                    return
                if done.is_set():
                    # The work ended during the renewal, so nothing else would release this claim.
                    self.store.release_action(action_id, self.owner)
            except Exception as exc:  # noqa: BLE001 - one store error must not drop the claim
                LOG.warning("claim renewal error: %s", type(exc).__name__)

    def _execute(self, action: dict[str, Any], actor: str, policy: dict[str, Any]) -> dict[str, Any]:
        investigation_id = action["investigation_id"]
        if action["action"] not in policy_allowlist(policy):
            # The allowlist is the last gate. Nothing has been applied yet.
            action = self._move(action, "executing", "verifying_health", claim=True)
            return self._roll_back(action, f"unknown action {action['action']}", actor)
        # Checked after the wait for the lock, which can end because the process stops.
        self._refuse_when_stopping()
        # An empty list says that the driver was called. Until then it is None, so a restart can tell them apart.
        action = self._move(action, "executing", "executing", claim=True, prior_values=[])
        try:
            prior = self._apply(action["action"], action["service"], before=lambda prior: self._start(action, prior))
        except Exception as exc:  # noqa: BLE001 - a failed apply is a failed action
            action = self.store.get_action(action["id"]) or action
            if action["status"] == "executing":
                action = self._move(action, "executing", "verifying_health", claim=True)
            return self._roll_back(action, f"action failed: {exc}", actor)
        action = self.store.get_action(action["id"]) or action
        if action["status"] == "executing":
            # This driver did not call `before`, so its prior values are stored now.
            action = self._move(action, "executing", "verifying_health", claim=True, prior_values=prior or [])
        self.store.audit(
            actor, "executed", {"action": action["action"], "action_id": action["id"]}, investigation_id
        )
        declared = Playbook(action["action"], action["service"])
        waiting = [follow_up for follow_up in self.system.follow_ups if follow_up.after == declared]
        deadline = self._deadline(action["action"])
        health = self._health_after_action(deadline, waiting)
        while (follow_up := self._asked_for(waiting, health)) is not None:
            self._refuse_when_stopping()
            waiting.remove(follow_up)
            if self._needs(follow_up, action, health, policy, actor):
                action, health = self._follow_up(follow_up, action, actor, deadline, waiting)
            else:
                health = self._health_after_action(deadline, waiting)
        return self._settle(action, health, actor)

    def _start(self, action: dict[str, Any], prior: list[list[Any]]) -> None:
        """Record the prior values before anything changes, so a crash can still roll back."""
        self._move(action, "executing", "verifying_health", claim=True, prior_values=prior)

    def _follow_up(
        self,
        follow_up: FollowUp,
        action: dict[str, Any],
        actor: str,
        deadline: float = 0.0,
        waiting: Sequence[FollowUp] = (),
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        detail: dict[str, Any] = {"action": follow_up.run.action}

        def record(prior: list[list[Any]]) -> None:
            """Store the follow-up's prior values before anything changes, as `_start` does for the action."""
            nonlocal action
            values = [*(action.get("prior_values") or []), *prior]
            action = self._move(action, "verifying_health", "verifying_health", claim=True, prior_values=values)

        try:
            self._apply(follow_up.run.action, follow_up.run.service, before=record)
        except Exception as exc:  # noqa: BLE001 - health decides the outcome of the parent action
            detail["error"] = str(exc)
        # The first action can still be taking effect, so a short limit here does not end its wait.
        health = self._health_after_action(max(deadline, self._deadline(follow_up.run.action)), waiting)
        self.store.audit(
            actor, "followup", {**detail, "recovered": self._recovered(health)}, action["investigation_id"]
        )
        return action, health

    def can_resume(self, action_id: str) -> bool:
        """Claim an interrupted action for `resume`. False while another remediator holds it."""
        return self.store.claim_action(action_id, self.owner, CLAIM_SECONDS) is not None

    def resume(self, action: dict[str, Any], actor: str = "remediator") -> dict[str, Any]:
        """Finish an action that a stopped remediator left in progress."""
        with self._claimed(action["id"]) as action, self.locks.execution:
            if action["status"] == "executing":
                return {"action": self._set_aside(action, actor)}
            self.store.audit(actor, "execution_resumed", {"action_id": action["id"]}, action["investigation_id"])
            # A follow-up may have run too, so the longest of their limits counts, from now.
            declared = Playbook(action["action"], action["service"])
            names = [each.run.action for each in self.system.follow_ups if each.after == declared]
            deadline = max(map(self._deadline, [action["action"], *names]))
            return self._settle(action, self._health_after_action(deadline), actor)

    def _set_aside(self, action: dict[str, Any], actor: str) -> dict[str, Any]:
        """End an action whose change was never recorded. It is not run here: its approval and policy can be outdated."""
        investigation = self.store.get_investigation(action["investigation_id"]) or {}
        called, again = action.get("prior_values") is not None, False
        if called:
            # By its contract the driver changed nothing yet, but nobody can check that, and it may have ended the process.
            reason = "the remediator stopped while the driver prepared the change; check the service before another repair"
        elif investigation.get("status") == "closed":
            reason = "the remediator stopped before the change, and the investigation is closed"
        else:
            attempts = self._start_attempts(investigation)
            again = attempts < START_ATTEMPTS
            reason = "the remediator stopped before the change; " + (
                "it is requested again" if again else f"it could not start after {attempts} attempts"
            )
            # First, so a stop between these two writes leaves an action that the next poll finds again.
            self.store.update_investigation(
                action["investigation_id"], status="remediation_pending", remediation_attempts=attempts
            )
        # Without `executed_at`, an action that never ran starts no cooldown.
        stamp = {} if called else {"executed_at": None}
        # Whoever closed the investigation has told the operator already.
        tells = called or (not again and investigation.get("status") != "closed")
        closing = self._closing(action, "blocked", reason) if tells else None
        ended = self._move(
            action, "executing", "blocked", claim=True, close=closing, reason=reason, superseded=again, **stamp
        )
        self.store.audit(
            actor, "execution_set_aside", {"action_id": action["id"], "reason": reason}, action["investigation_id"]
        )
        return ended

    def _start_attempts(self, investigation: dict[str, Any]) -> int:
        """Failed starts, with the action that is set aside now. The poll counts most of them too, so the larger number is right."""
        earlier = [row for row in self.store.list_actions(investigation["id"]) if row.get("superseded")]
        return max(int(investigation.get("remediation_attempts") or 0), len(earlier) + 1)

    def _refuse_when_stopping(self) -> None:
        if self.stopping.is_set():
            raise RemediatorStopping("the remediator stops, so it starts no other change")

    def _settle(self, action: dict[str, Any], health: dict[str, Any], actor: str) -> dict[str, Any]:
        healthy = self._recovered(health)
        self.store.audit(
            actor, "health_check", {"recovered": healthy, "health": health}, action["investigation_id"]
        )
        if not healthy:
            return self._roll_back(action, "health did not recover", actor)
        action = self._move(
            action,
            "verifying_health",
            "succeeded",
            claim=True,
            close=self._closing(action, "succeeded"),
            health_result="recovered",
            prior_values=action.get("prior_values"),
        )
        return {"action": action, "health": health}

    def _roll_back(self, action: dict[str, Any], reason: str, actor: str) -> dict[str, Any]:
        if self.store.claim_action(action["id"], self.owner, CLAIM_SECONDS) is None:
            raise ActionConflict(f"action {action['id']} is finished or claimed by another remediator")
        prior = action.get("prior_values") or []
        status = "rolled_back"
        try:
            self.driver.restore(prior)
        except Exception as exc:  # noqa: BLE001 - reported to the operator below
            status = "rollback_failed"
            reason = f"{reason}; rollback failed: {exc}"
        action = self._move(
            action,
            "verifying_health",
            status,
            claim=True,
            close=self._closing(action, status, reason),
            health_result="not_recovered",
            prior_values=prior,
            reason=reason,
        )
        self.store.audit(
            actor,
            "rollback" if status == "rolled_back" else "rollback_failed",
            {"action_id": action["id"], "reason": reason, "restored": prior},
            action["investigation_id"],
        )
        return {"action": action, "health": self._read_health()}

    def _needs(
        self,
        follow_up: FollowUp,
        action: dict[str, Any],
        health: dict[str, Any],
        policy: dict[str, Any],
        actor: str = "remediator",
    ) -> bool:
        """The system declares the follow-up as part of the same repair. The policy still decides."""
        if follow_up.after != Playbook(action["action"], action["service"]):
            return False
        if follow_up.run.action not in policy_allowlist(policy):
            return False
        if not _flag_is_false(follow_up, health):
            return False
        if not self._follow_up_contained(follow_up, action, policy, actor):
            return False
        return self._check_cooldown(follow_up.run.service, policy, exclude_action_id=action["id"])[0]

    def _follow_up_contained(
        self, follow_up: FollowUp, action: dict[str, Any], policy: dict[str, Any], actor: str
    ) -> bool:
        """The blast radius check of a follow-up. A refusal goes to the audit log, as no stored check shows it."""
        run = follow_up.run
        try:
            passed, reason = self._check_blast_radius(run.action, run.service, policy)
        except Exception as exc:  # noqa: BLE001 - the parent action must still be verified or rolled back
            # Only the type: the message can hold a secret, and operators read the audit log.
            passed, reason = False, f"the affected services could not be read: {type(exc).__name__}"
        if not passed:
            self.store.audit(
                actor,
                "followup_blocked",
                {"action": run.action, "action_id": action["id"], "reason": reason, "check": "blast_radius"},
                action["investigation_id"],
            )
        return passed

    # Records -----------------------------------------------------------------

    def _move(
        self, action: dict[str, Any], expected: str, status: str, claim: bool = False, **fields: Any
    ) -> dict[str, Any]:
        """Change the state. With `claim`, only while no other remediator holds the action."""
        held = (self.owner, CLAIM_SECONDS) if claim else None
        updated = self.store.transition_action(action["id"], expected, status, claim=held, **fields)
        if updated is None:
            raise ActionConflict(f"action {action['id']} is no longer {expected}, or another remediator holds it")
        return updated

    def _block(
        self,
        action: dict[str, Any],
        expected: str,
        failed: dict[str, Any],
        actor: str,
        approval: Optional[dict[str, str]] = None,
    ) -> dict[str, Any]:
        blocked = self.store.transition_action(
            action["id"],
            expected,
            "blocked",
            approval=approval,
            close=self._closing(action, "blocked", failed["reason"]),
            reason=failed["reason"],
        )
        if blocked is None:
            self._refuse(self.store.get_action(action["id"]) or action, "approve", actor)
        self.store.audit(
            actor,
            "remediation_blocked",
            {"action": action["action"], "reason": failed["reason"], "check": failed["check_name"]},
            action["investigation_id"],
        )
        return blocked

    def _closing(self, action: dict[str, Any], status: str, reason: Optional[str] = None) -> tuple[str, dict[str, Any]]:
        """What the store writes together with a terminal status. It closes the investigation, which releases the fingerprint.

        In a later write, a crash between the two would leave the investigation open, and nothing would look at it again.
        """
        assert status in TERMINAL_ACTION_STATUSES
        return f"remediation {status}", self._status_body(action, status, reason)

    def _notify(self, action: dict[str, Any], status: str) -> None:
        self.store.enqueue_notification(
            action["investigation_id"], "remediation_status", self._status_body(action, status)
        )

    def _status_body(self, action: dict[str, Any], status: str, reason: Optional[str] = None) -> dict[str, Any]:
        details = {"action": action["action"], "action_id": action["id"]}
        investigation = self.store.get_investigation(action["investigation_id"]) or {}
        namespace = (investigation.get("diagnosis_detail") or {}).get("namespace")
        if namespace:
            details["namespace"] = namespace
        reason = reason or action.get("reason")
        if reason:
            details["reason"] = reason
        return status_body(action["investigation_id"], action["service"], status, **details)

    # Policy ------------------------------------------------------------------

    def _evaluate(
        self,
        investigation: dict[str, Any],
        action: str,
        service: str,
        mode: str,
        allowed_modes: frozenset[str],
        exclude_action_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Run the six checks in order. Checks after the first failure are not evaluated."""
        evaluators: dict[str, Callable[[], tuple[bool, str]]] = {
            "supported_verdict": lambda: self._check_verdict(investigation),
            "confidence_and_evidence": lambda: self._check_confidence(investigation),
            "allowlist": lambda: self._check_allowlist(action),
            "blast_radius": lambda: self._check_reach(investigation, action, service),
            "cooldown": lambda: self._check_cooldown(service, self.policy, exclude_action_id),
            "mode": lambda: (
                mode in allowed_modes,
                f"mode {mode} allows this step" if mode in allowed_modes else f"mode {mode} does not allow execution",
            ),
        }
        checks: list[dict[str, Any]] = []
        failed_at: Optional[str] = None
        for name in CHECK_NAMES:
            if failed_at:
                checks.append({"check_name": name, "passed": None, "reason": f"not evaluated after {failed_at}"})
                continue
            passed, reason = evaluators[name]()
            checks.append({"check_name": name, "passed": passed, "reason": reason})
            if not passed:
                failed_at = name
        return checks

    @staticmethod
    def _check_verdict(investigation: dict[str, Any]) -> tuple[bool, str]:
        verdict = investigation.get("verdict")
        return verdict == "supported", f"verdict is {verdict}"

    def _check_confidence(self, investigation: dict[str, Any]) -> tuple[bool, str]:
        confidence = float(investigation.get("confidence") or 0)
        floor = float(self.policy["confidence_floor"])
        handles = investigation.get("cited_handles") or []
        if not handles:
            return False, "the diagnosis cites no stored evidence"
        if confidence < floor:
            return False, f"evidence score {confidence:.2f} is below the floor {floor:.2f}"
        return True, f"evidence score {confidence:.2f} with {len(handles)} cited handles"

    def _check_allowlist(self, action: str) -> tuple[bool, str]:
        allowed = action in policy_allowlist(self.policy)
        return allowed, "action is allowlisted" if allowed else f"action {action} is not allowlisted"

    def _check_reach(self, investigation: dict[str, Any], action: str, service: str) -> tuple[bool, str]:
        """The namespace first: this can be a request that no playbook selected."""
        objection = namespace_objection(self.system, investigation)
        if objection:
            return False, objection
        passed, reason = self._check_blast_radius(action, service, self.policy)
        namespace = self.system.playbook_namespace
        return passed, f"{reason} in namespace {namespace}" if namespace else reason

    def _check_blast_radius(self, action: str, service: str, policy: dict[str, Any]) -> tuple[bool, str]:
        target = action_target(self.system, action, service)
        affected = self._affected_services(target)
        limit = int(policy["blast_radius"])
        names = ", ".join(affected)
        if len(affected) > limit:
            return False, f"affects {len(affected)} services ({names}), over the limit of {limit}"
        return True, f"affects {len(affected)} of {limit} allowed services ({names})"

    def _affected_services(self, target: str) -> list[str]:
        """The target, then every service that needs it, directly or through others. Each is listed once, nearest first."""
        affected = {target: None}  # a dict keeps the order
        waiting = deque([target])
        while waiting:
            for service in self.store.get_dependents(waiting.popleft()):
                # The graph can hold a cycle, so a service that was seen is not followed again.
                if service not in affected:
                    affected[service] = None
                    waiting.append(service)
        return list(affected)

    def _check_cooldown(
        self, service: str, policy: dict[str, Any], exclude_action_id: Optional[str]
    ) -> tuple[bool, str]:
        # A repair can take longer to settle than the cooldown lasts.
        if any(
            row["service"] == service and row["id"] != exclude_action_id
            for status in UNFINISHED_STATUSES
            for row in self.store.list_actions(status=status)
        ):
            return False, f"an earlier repair of {service} has not finished"
        last = self.store.last_action_at(service, exclude_action_id=exclude_action_id)
        if last is not None and time.time() - last < float(policy["cooldown_seconds"]):
            return False, f"{service} is inside the remediation cooldown window"
        return True, "cooldown window is clear"

    # State -------------------------------------------------------------------

    def _apply(
        self, action: str, service: str, before: Optional[Callable[[list[list[Any]]], None]] = None
    ) -> list[list[Any]]:
        target = action_target(self.system, action, service)
        with client_span(
            f"apply {action} {target}",
            **{"remediation.action": action, "remediation.service": target},
        ):
            # Only for a cluster, so other drivers need no new argument.
            scope = {"namespace": self.system.playbook_namespace} if self.system.playbook_namespace else {}
            return self.driver.apply(action, service, before, **scope)

    # Health ------------------------------------------------------------------

    def _recovered(self, health: dict[str, Any]) -> bool:
        return recovered(health, self.system.health_services)

    def _read_health(self) -> dict[str, Any]:
        """The answer of the probe. A probe that raises gives no evidence, so its action is rolled back."""
        try:
            return self.health.check()
        except Exception as exc:  # noqa: BLE001 - an error must not leave the change in place
            # Only the type: the message can hold a secret, and operators read the audit log.
            LOG.warning("health probe error: %s", type(exc).__name__)
            return {"probe_error": type(exc).__name__}

    def _deadline(self, action: str) -> float:
        return time.monotonic() + settle_seconds(self.system, action)

    def _asked_for(self, waiting: Sequence[FollowUp], health: dict[str, Any]) -> Optional[FollowUp]:
        """The first follow-up that the health answer asks for. Services do not recover without it."""
        if self._recovered(health):
            return None
        return next((each for each in waiting if _flag_is_false(each, health)), None)

    def _health_after_action(self, deadline: float, waiting: Sequence[FollowUp] = ()) -> dict[str, Any]:
        """The first answer that is healthy or asks for a follow-up, or the last one before the deadline.

        A change takes time to show: a container starts, a server is scraped, an alert ends.
        """
        health = self._read_health()
        while not self._recovered(health) and self._asked_for(waiting, health) is None:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            if self.stopping.wait(min(HEALTH_POLL_SECONDS, left)):
                raise RemediatorStopping("the remediator stops, and its next start finishes this action")
            health = self._read_health()
        return health


def _flag_is_false(follow_up: FollowUp, health: dict[str, Any]) -> bool:
    return not (health.get(follow_up.run.service) or {}).get(follow_up.needed_when_false, True)


def _first_failure(checks: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    return next((check for check in checks if check.get("passed") is False), None)


def recovered(health: dict[str, Any], services: tuple[str, ...]) -> bool:
    """True only on evidence: a service that the answer leaves out counts as unhealthy, and so does no service at all."""
    firing = [alert for alert in health.get("alerts") or [] if alert.get("status") == "firing"]
    return bool(services) and not firing and all(bool((health.get(name) or {}).get("healthy")) for name in services)
