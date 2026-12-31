"""Safety mutation checks: remove one control at a time and require a test to fail.

    python -m tests.mutation

Each mutation runs in its own copy of this folder, so the working tree never changes.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COPIED = ("incident_agent", "tests", "pyproject.toml", "requirements.txt", "requirements-recording.txt", "README.md", "docs")


@dataclass(frozen=True)
class Mutation:
    control: str
    file: str
    old: str
    new: str
    tests: tuple[str, ...]


MUTATIONS = (
    Mutation(
        "playbook mapping",
        "incident_agent/shared/system.py",
        """return system.playbooks.get((str(detail.get("service") or ""), str(detail.get("cause_category") or "")))""",
        "return next(iter(system.playbooks.values()), None)",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "verifier evidence inspection",
        "incident_agent/investigation/verifier.py",
        "unread = sorted(required - fetched, key=evidence_order) if verdict == \"supported\" else []",
        "unread = []",
        ("tests/investigation/test_investigation.py",),
    ),
    Mutation(
        "a finding of a subagent is no source",
        "incident_agent/investigation/diagnosis.py",
        """        and by_handle[handle]["tool_name"] != FINDING_TOOL\n""",
        "",
        ("tests/investigation/test_investigation.py",),
    ),
    Mutation(
        "caps are finite numbers",
        "incident_agent/shared/config.py",
        "if not math.isfinite(value) or not 0 <= value <= most:",
        "if value < 0 or value > most:",
        ("tests/shared/test_config.py",),
    ),
    Mutation(
        "limits are read before a claim",
        "incident_agent/investigation/worker.py",
        "    check_limits()\n    system = system or load_system()",
        "    system = system or load_system()",
        ("tests/shared/test_config.py",),
    ),
    Mutation(
        "namespace of a cluster repair",
        "incident_agent/shared/system.py",
        "if found and found == system.playbook_namespace:",
        "if found:",
        ("tests/shared/test_system.py",),
    ),
    Mutation(
        "namespace that was never read",
        "incident_agent/investigation/diagnosis.py",
        'namespace if namespace in namespaces_of(detail["service"]) else ""',
        "namespace",
        ("tests/investigation/test_worker.py",),
    ),
    Mutation(
        "exact object in a namespace",
        "incident_agent/tools/kubernetes/objects.py",
        "and wanted in _shown(row)",
        "and any(wanted[1] in name for _, name in _shown(row))",
        ("tests/tools/test_kubernetes_objects.py",),
    ),
    Mutation(
        "named credentials in a cluster",
        "incident_agent/tools/kubernetes/private.py",
        'elif key == "value" and isinstance(name, str) and _NAMED.search(name)',
        "elif False",
        ("tests/tools/test_kubernetes_private.py",),
    ),
    Mutation(
        "credentials in the text of a ConfigMap",
        "incident_agent/tools/kubernetes/private.py",
        "            if match:\n",
        "            if False:\n",
        ("tests/tools/test_kubernetes_private.py",),
    ),
    Mutation(
        "the token of a service account",
        "incident_agent/tools/kubernetes/private.py",
        '"ResourceQuota", "Service"',
        '"ResourceQuota", "Secret", "Service"',
        ("tests/tools/test_kubernetes_private.py",),
    ),
    Mutation(
        "descriptions of unknown kinds",
        "incident_agent/tools/kubernetes/private.py",
        "    return known and len(found)",
        "    return True or len(found)",
        ("tests/tools/test_kubernetes_private.py",),
    ),
    Mutation(
        "failed lookups as answers",
        "incident_agent/investigation/diagnosis.py",
        'for name in ("degraded", "error", "not_found"))',
        'for name in ("degraded", "not_found"))',
        ("tests/investigation/test_investigation.py",),
    ),
    Mutation(
        "reading of failed queries",
        "incident_agent/investigation/verifier.py",
        "required = readable_handles(cited, evidence)",
        "required = answered_handles(cited, evidence)",
        ("tests/investigation/test_verifier.py",),
    ),
    Mutation(
        "failed lookups as support",
        "incident_agent/investigation/investigation.py",
        "elif not answered_handles(cited, evidence):",
        "elif False:",
        ("tests/investigation/test_investigation.py",),
    ),
    Mutation(
        "no-fault answers",
        "incident_agent/investigation/investigation.py",
        "if detail and self.environment.fault_is_given and names_no_fault(detail):",
        "if False:",
        ("tests/investigation/test_given_fault.py",),
    ),
    Mutation(
        "no fault found needs proof",
        "incident_agent/investigation/investigation.py",
        "elif claims_no_fault(detail):",
        "elif False:",
        ("tests/investigation/test_no_fault.py",),
    ),
    Mutation(
        "verifier checks",
        "incident_agent/investigation/diagnosis.py",
        'if any(answer in {"no", "false"} for answer in answers):',
        "if False:",
        ("tests/investigation/test_given_fault.py",),
    ),
    Mutation(
        "follow-up of the named object",
        "incident_agent/investigation/investigation.py",
        "if self.environment.follow_up is None:",
        "if True:",
        ("tests/tools/test_kubernetes_environment.py",),
    ),
    Mutation(
        "metric selection",
        "incident_agent/tools/services.py",
        """selector = query or '{__name__=~"%s_(%s)"}' % (service, "|".join(METRIC_NAMES))""",
        'selector = query or "up"',
        ("tests/tools/test_services.py",),
    ),
    Mutation(
        "log results",
        "incident_agent/tools/services.py",
        '"records": self._records("logs", service, url, query)}',
        '"records": []}',
        ("tests/tools/test_services.py",),
    ),
    Mutation(
        "evidence tool schema",
        "incident_agent/tools/evidence.py",
        'EVIDENCE_PARAMETERS = tool_schema(\n    ["handle"],',
        'EVIDENCE_PARAMETERS = tool_schema(\n    [],',
        ("tests/tools/test_services.py", "tests/investigation/test_llm.py"),
    ),
    Mutation(
        "confidence and evidence check",
        "incident_agent/remediation/remediation.py",
        "def _check_confidence(self, investigation: dict[str, Any]) -> tuple[bool, str]:\n",
        'def _check_confidence(self, investigation: dict[str, Any]) -> tuple[bool, str]:\n        return True, "skipped"\n',
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "unknown policy key",
        "incident_agent/remediation/remediation.py",
        "if key not in POLICY_KEYS:",
        "if False:",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "repeated policy key",
        "incident_agent/shared/yamlutil.py",
        "if (key.tag, key.value) in names:",
        "if False:",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "policy numbers are finite and in range",
        "incident_agent/remediation/remediation.py",
        "if not math.isfinite(number) or not 0 <= number <= most:",
        "if False:",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "allowlist check at execution",
        "incident_agent/remediation/remediation.py",
        'if action["action"] not in policy_allowlist(policy):',
        "if False:",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "a finished repair closes its investigation",
        "incident_agent/storage/store.py",
        "            if close:\n                reason, body = close\n",
        "            if False:\n                reason, body = close\n",
        ("tests/storage/test_store_contract.py",),
    ),
    Mutation(
        "rollback after a health probe error",
        "incident_agent/remediation/remediation.py",
        "except Exception as exc:  # noqa: BLE001 - an error must not leave the change in place",
        "except ZeroDivisionError as exc:",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "time for a repair to settle",
        "incident_agent/remediation/remediation.py",
        "            if left <= 0:\n",
        "            if True:\n",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "no new change while the process stops",
        "incident_agent/remediation/remediation.py",
        "        if self.stopping.is_set():\n            raise RemediatorStopping",
        "        if False:\n            raise RemediatorStopping",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "closed investigation stays closed",
        "incident_agent/remediation/remediation.py",
        'elif investigation.get("status") == "closed":',
        "elif False:",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "limit of the starts of a repair",
        "incident_agent/remediation/remediation.py",
        "again = attempts < START_ATTEMPTS",
        "again = True",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "one unfinished repair of a service",
        "incident_agent/remediation/remediation.py",
        'row["service"] == service and row["id"] != exclude_action_id\n',
        "False\n",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "one action per investigation",
        "incident_agent/storage/store.py",
        'row["investigation_id"] == action["investigation_id"] and not row.get("superseded")',
        "False",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "claim of an undecided action",
        "incident_agent/remediation/remediation.py",
        "                claim=(self.owner, CLAIM_SECONDS),\n            )\n            if record is None:",
        "            )\n            if record is None:",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "remediator authentication",
        "incident_agent/remediation/remediator_service.py",
        "def _authorized(handler: JsonHandler) -> None:\n",
        "def _authorized(handler: JsonHandler) -> None:\n    return\n",
        ("tests/remediation/test_remediation.py", "tests/test_loop.py"),
    ),
    Mutation(
        "tools only read",
        "incident_agent/tools/registry.py",
        'if tool.effect != "read":',
        "if False:",
        ("tests/tools/test_registry.py",),
    ),
    Mutation(
        "explicit toolsets",
        "incident_agent/tools/registry.py",
        "for name in dict.fromkeys(names) if name != EVIDENCE",
        "for name in known if name != EVIDENCE",
        ("tests/tools/test_registry.py",),
    ),
    Mutation(
        "complete service graph",
        "incident_agent/remediation/remediator_service.py",
        "    if missing:\n",
        "    if False:\n",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "blast radius of indirect dependents",
        "incident_agent/remediation/remediation.py",
        "                    waiting.append(service)\n",
        "",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "blast radius of a follow-up",
        "incident_agent/remediation/remediation.py",
        "if not self._follow_up_contained(follow_up, action, policy, actor):",
        "if False:",
        ("tests/remediation/test_remediation.py",),
    ),
    Mutation(
        "close without a playbook",
        "incident_agent/investigation/worker.py",
        "    if playbook_for(system, investigation) is None:\n",
        "    if False:\n",
        ("tests/investigation/test_worker.py",),
    ),
    Mutation(
        "namespace of an alert",
        "incident_agent/investigation/worker.py",
        "if is_namespace(name)",
        "if name",
        ("tests/investigation/test_worker.py",),
    ),
    Mutation(
        "cluster command arguments",
        "incident_agent/tools/kubernetes/toolset.py",
        "if len(text) > 253 or not pattern.fullmatch(text):",
        "if False:",
        ("tests/tools/test_kubernetes.py",),
    ),
    Mutation(
        "cluster Secret values",
        "incident_agent/tools/kubernetes/private.py",
        'if kind == "Secret" and key in ("data", "stringData") and isinstance(item, dict):',
        "if False:",
        ("tests/tools/test_kubernetes.py",),
    ),
    Mutation(
        "credentials that differ",
        "incident_agent/tools/kubernetes/credentials.py",
        'values.setdefault(shown["fingerprint"], ',
        'values.setdefault("same", ',
        ("tests/tools/test_kubernetes.py",),
    ),
    Mutation(
        "web page at the alert intake",
        "incident_agent/shared/httpapi.py",
        'if self.headers.get("Origin") is not None:',
        "if False:",
        ("tests/intake/test_control_plane.py",),
    ),
    Mutation(
        "foreign host at the alert intake",
        "incident_agent/shared/httpapi.py",
        "if (extra or self._on_loopback()) and not",
        "if False and not",
        ("tests/intake/test_control_plane.py",),
    ),
)


def mutated(source: str, mutation: Mutation) -> str:
    if source.count(mutation.old) != 1:
        raise SystemExit(f"mutation {mutation.control!r} does not match {mutation.file} exactly once")
    return source.replace(mutation.old, mutation.new)


def _run(folder: Path, name: str, mutation: Mutation | None, tests: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    copy = folder / name.replace(" ", "-")
    copy.mkdir()
    for item in COPIED:
        source = ROOT / item
        if source.is_dir():
            shutil.copytree(source, copy / item, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(source, copy / item)
    if mutation:
        target = copy / mutation.file
        target.write_text(mutated(target.read_text(encoding="utf-8"), mutation), encoding="utf-8")
    environment = {**os.environ, "PYTHONPATH": str(copy), "PYTHONDONTWRITEBYTECODE": "1"}
    # The memory store covers these controls, and parallel copies must not share a database.
    for variable in ("TEST_DATABASE_URL", "REQUIRE_POSTGRES"):
        environment.pop(variable, None)
    command = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *tests]
    return subprocess.run(command, cwd=copy, env=environment, capture_output=True, text=True, check=False)


def main() -> int:
    every_test = tuple(sorted({name for item in MUTATIONS for name in item.tests}))
    with tempfile.TemporaryDirectory() as temporary, ThreadPoolExecutor(4) as pool:
        folder = Path(temporary).resolve()
        control = pool.submit(_run, folder, "control", None, every_test)
        runs = [(item, pool.submit(_run, folder, item.control, item, item.tests)) for item in MUTATIONS]
        failed = control.result().returncode != 0
        print(f"{'FAIL' if failed else 'PASS'} control: unmodified source")
        if failed:
            print(control.result().stdout[-3000:])
        for item, run in runs:
            result = run.result()
            # Exit code 1 means a test failed. Any other code means the tests did not run properly.
            caught = result.returncode == 1
            named = [line for line in result.stdout.splitlines() if line.startswith("FAILED")]
            detail = named[0].split(" - ")[0].removeprefix("FAILED ") if named else f"pytest exit {result.returncode}"
            print(f"{'PASS' if caught else 'FAIL'} {item.control}: {detail}")
            failed = failed or not caught
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
