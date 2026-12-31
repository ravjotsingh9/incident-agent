"""The documents say what the code does: names, tools, settings, commands, links, and examples that run."""

from __future__ import annotations

import http.server
import importlib
import json
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Iterator

import pytest

from incident_agent.console.console_app import trace_url
from incident_agent.intake.control_plane import ControlPlaneHandler
from incident_agent.investigation.environment import service_environment
from incident_agent.investigation.llm import requests_per_minute
from incident_agent.remediation.remediation import load_policy
from incident_agent.shared import config
from incident_agent.shared.system import ConfigurationError, System
from incident_agent.tools.base import ToolError
from incident_agent.tools.kubernetes.environment import KUBERNETES
from incident_agent.tools.kubernetes.private import Hider
from incident_agent.tools.registry import BUILT_IN, RunTools
from tests.conftest import ROOT
from tests.publishing import problems, published

README, OPERATE, API, TOOLS, SECURITY = ((ROOT / name).read_text(encoding="utf-8") for name in ("README.md", "docs/operate.md", "docs/api.md", "docs/tools.md", "docs/security.md"))
PROJECT = {ROOT / name: (ROOT / name).read_text(encoding="utf-8") for name in ("CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md")}
SPEC_README = ROOT / "openspec" / "README.md"
SOURCE = "\n".join(path.read_text(encoding="utf-8") for path in (ROOT / "incident_agent").rglob("*.py"))


def test_the_api_page_lists_exactly_the_public_names() -> None:
    listed = {}
    for module, names in re.findall(r"^\| `api\.(\w+)` \| (.+) \|$", API, re.MULTILINE):
        listed[module] = set(re.findall(r"`(\w+)`", names))
    folder = ROOT / "incident_agent" / "api"
    offered = {path.stem: set(importlib.import_module(f"incident_agent.api.{path.stem}").__all__) for path in folder.glob("[a-z]*.py")}
    assert listed == offered


def test_the_tools_page_lists_exactly_the_tools() -> None:
    listed: dict[str, set[str]] = {}
    name = ""
    for toolset, tools in re.findall(r"^\| (?:`([\w-]+)`)? ?\| (`.+?`) \| ", TOOLS.split("## Settings")[0], re.MULTILINE):
        name = toolset or name
        listed.setdefault(name, set()).update(re.findall(r"`(\w+)`", tools))
    assert listed == {toolset.name: {tool.name for tool in toolset.tools} for toolset in BUILT_IN}


def test_every_setting_is_documented_and_every_documented_one_is_read() -> None:
    rows = re.findall(r"^\| (`[A-Z][A-Z0-9_]+`(?:, `[A-Z][A-Z0-9_]+`)*) \|", OPERATE + TOOLS, re.MULTILINE)
    documented = {name for row in rows for name in re.findall(r"`(\w+)`", row)}
    read = set(re.findall(r"environ(?:\.get\(|\[)\s*\"([A-Z][A-Z0-9_]+)\"", SOURCE))
    named = set(re.findall(r"\"([A-Z][A-Z0-9_]+)\"", SOURCE))
    assert read - documented == set() and documented - named == set()
    settings = {name for toolset in BUILT_IN for name in toolset.settings}
    assert settings <= documented


def _defaults(page: str) -> dict[str, str]:
    """The last cell of each settings table, for each name in the first one."""
    found = {}
    for names, default in re.findall(r"^\| (`[A-Z][A-Z0-9_]+`(?:, `[A-Z][A-Z0-9_]+`)*) \|.*\| ([^|]+) \|$", page, re.MULTILINE):
        listed = re.findall(r"`(\w+)`", names)
        values = default.split(", ") if default.count(", ") == len(listed) - 1 else [default] * len(listed)
        found.update({name: value.strip("`") for name, value in zip(listed, values, strict=True)})
    return found


def _only(pattern: str, path: Path) -> str:
    [found] = re.findall(pattern, path.read_text(encoding="utf-8"))
    return found


def test_the_documented_defaults_are_those_of_the_code(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    listed = _defaults(OPERATE) | _defaults(TOOLS)
    for name in listed:
        monkeypatch.delenv(name, raising=False)
    numbers = {f"INVESTIGATION_{name.upper()}": value for name, value in config.investigation_budget().items()}
    numbers["ALERT_GROUP_SECONDS"] = config.alert_group_seconds()
    numbers["LLM_REQUESTS_PER_MINUTE"] = requests_per_minute()
    numbers["LLM_COST_PER_1K_INPUT"], numbers["LLM_COST_PER_1K_OUTPUT"] = config.cost_rates()
    assert {name: float(listed[name]) for name in numbers} == numbers
    environments = (service_environment((), ()), KUBERNETES)
    assert re.findall(r"\d+", listed["INVESTIGATION_COMPACTION_CHARS"]) == [str(each.compaction_chars) for each in environments]
    names = {
        "prometheus": "PROMETHEUS_URL", "logs": "LOGS_URL", "loki": "LOKI_URL", "sentry": "SENTRY_URL", "glitchtip": "GLITCHTIP_URL",
        "changes": "CHANGE_HISTORY_URL", "git": "GIT_LOCAL_URL", "telemetry_profile": "TELEMETRY_PROFILE",
    }
    assert {names[key]: value for key, value in config.endpoints().items()} == {name: listed[name] for name in names.values()}
    assert listed["LLM_PROVIDER"] == config.provider_name() and trace_url().startswith(listed["TRACE_VIEWER_URL"] + "/")
    # These have no function of their own, so the source is read.
    assert {listed["HOST"].partition("`")[0]} == set(re.findall(r'environ\.get\("HOST"\) or "([^"]+)"', SOURCE))
    ports = {name: int(port) for name, port in re.findall(r"^\| ([A-Z][\w ]+) \| .+ \| (\d+) \|$", OPERATE.split("## Settings")[0], re.MULTILINE)}
    files = {"Alert intake": "intake/api.py", "Console": "console/console_app.py", "Remediator": "remediation/remediator_service.py"}
    assert ports == {name: int(_only(r"service_port\((\d+)\)", ROOT / "incident_agent" / file)) for name, file in files.items()}
    assert listed["LIVE_INVESTIGATION"] == _only(r'environ\.get\("LIVE_INVESTIGATION", "(\d)"\) == "1"', ROOT / "incident_agent/investigation/worker.py")
    assert listed["FIXTURE_READS_SERVICES"] == "0" and 'environ.get("FIXTURE_READS_SERVICES") == "1"' in SOURCE
    empty = tmp_path / "remediation.policy.yaml"
    empty.write_text("", encoding="utf-8")
    policy = load_policy(empty, System())
    keys = dict(re.findall(r"^\| `(mode|confidence_floor|cooldown_seconds|blast_radius)` \|.*\| `?([^|`]+)`? \|$", OPERATE, re.MULTILINE))
    assert keys == {name: str(policy[name]).removesuffix(".0") for name in keys} and len(keys) == 4


def test_the_api_page_lists_the_addresses_of_the_intake() -> None:
    table = API.split("## HTTP addresses")[1]
    for _, path in ControlPlaneHandler.routes:
        assert re.search(rf"`(?:GET |POST )?{re.escape(path.rstrip('*'))}(?:<\w+>)?`", table), path


def test_every_command_names_a_module_and_every_link_a_file() -> None:
    commands = re.findall(r"python3? -m ((?:incident_agent|tests)(?:\.\w+)+)", README + OPERATE)
    assert len(commands) >= 7
    shell = "\n".join(re.findall(r"```bash\n(.*?)```", README + OPERATE, re.DOTALL))
    assert shell and not re.search(r"(?<![\"'\w])[\w-]+>=\d", shell), "an unquoted version range"
    for module in commands:
        assert (ROOT / (module.replace(".", "/") + ".py")).is_file(), module
    for page, text in {ROOT / "README.md": README, ROOT / "docs" / "operate.md": OPERATE, ROOT / "docs" / "api.md": API, ROOT / "docs" / "tools.md": TOOLS, ROOT / "docs" / "security.md": SECURITY, SPEC_README: SPEC_README.read_text(encoding="utf-8"), **PROJECT}.items():
        for target in re.findall(r"\]\(([^)\s]+)\)", text):
            if target.startswith("https://"):
                continue
            name, _, anchor = target.partition("#")
            linked = (page.parent / name) if name else page
            assert linked.exists(), target
            headings = re.findall(r"^#+ (.+)$", linked.read_text(encoding="utf-8"), re.MULTILINE) if anchor else []
            assert not anchor or anchor in {re.sub(r"[^\w -]", "", item.lower()).replace(" ", "-") for item in headings}, target


def test_the_readme_links_every_project_file() -> None:
    assert not [path.name for path in PROJECT if f"]({path.name})" not in README]
    version = re.search(r'^version = "(.+)"$', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.MULTILINE)
    assert version and f"## {version[1]}\n" in PROJECT[ROOT / "CHANGELOG.md"]


def test_the_security_page_names_what_is_hidden() -> None:
    [listed] = re.findall(r"A name looks like a credential when it contains (.+?)\. Upper", SECURITY)
    names = re.findall(r"`([^`]+)`", listed)
    for name in [*names, "MAX_TOKENS"]:
        shown = Hider().hide({"name": f"my-{name}-1", "value": "some-value"})
        assert "fingerprint" in shown["value"], name
    assert len(names) == 10
    [others] = re.findall(r"It does not match other names, such as (.+?)\.\n", SECURITY)
    for name in ["DATABASE_URL", *re.findall(r"`([^`]+)`", others)]:
        assert Hider().hide({"name": name, "value": "some-value"})["value"] == "some-value", name


def test_every_policy_example_loads(tmp_path: Path) -> None:
    blocks = re.findall(r"```yaml\n(.*?)```", README + OPERATE + API + TOOLS, re.DOTALL)
    examples = [block for block in blocks if "remediation.policy.yaml" in block]
    assert examples
    for example in examples:
        path = tmp_path / "remediation.policy.yaml"
        path.write_text(example, encoding="utf-8")
        load_policy(path, System())


def test_the_folder_holds_nothing_private(tmp_path: Path) -> None:
    assert problems(published(ROOT)) == []
    for name, text in {"a.md": "see /home/someone/notes", "b.py": 'KEY = "ghp_' + "a1" * 18 + '"', "c.md": "http://wiki.corp/x", "d.md": "http://web.shop.svc.cluster.local:80"}.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    for cache in (".ruff_cache", ".mypy_cache"):  # The checks of CONTRIBUTING.md leave these, with local paths in them.
        (tmp_path / cache).mkdir()
        (tmp_path / cache / "entry").write_text("/home/someone/checkout", encoding="utf-8")
    assert [line.split(":")[0] for line in problems(published(tmp_path))] == ["a.md", "b.py", "c.md"]


# The examples ------------------------------------------------------------------------------


@pytest.fixture
def examples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Every example of both pages, saved under the name in its first line."""
    found = re.findall(r"```(?:python|javascript|yaml)\n(?:#|//) ([\w.]+)\n(.*?)```", API + TOOLS, re.DOTALL)
    for name, text in found:
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert len(found) == 8
    monkeypatch.syspath_prepend(str(tmp_path))
    yield tmp_path
    for name, _ in found:
        sys.modules.pop(name.partition(".")[0], None)


def test_the_example_repair_runs_after_an_approval(examples: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from incident_agent.api.storage import MemoryStore
    from incident_agent.api.system import load_system, playbook_for

    monkeypatch.setenv("INCIDENT_SYSTEM", "my_system:SYSTEM")
    monkeypatch.setenv("INCIDENT_HOME", str(examples))
    remediator = importlib.import_module("my_remediator")
    system = load_system()
    store = MemoryStore(system=system)
    [accepted] = store.accept_alerts([{
        "alert_id": "a", "fingerprint": "orders-errors", "correlation_key": "service:orders", "service": "orders",
        "alert_name": "OrdersFailing", "resolved": False, "payload": {},
    }])
    investigation = store.get_investigation(accepted["investigation"]["id"])
    store.add_evidence(investigation["id"], "query_metrics", {}, {"ok": True}, "errors")
    detail = {"service": "orders", "cause_category": "bad_release", "evidence": ["ev-1"]}
    fields = {"status": "diagnosed", "verdict": "supported", "confidence": 0.9, "diagnosis_detail": detail, "cited_handles": ["ev-1"]}
    diagnosed = {**investigation, **fields}
    store.update_investigation(investigation["id"], **fields)
    planned = playbook_for(system, diagnosed)
    assert planned and planned.action == "rollback"
    executor = remediator.executors(store)()
    action = executor.request(diagnosed, planned.action, planned.service)["action"]
    assert action["status"] == "awaiting_approval" and remediator.releases["orders"] == "v2-broken"
    claimed = executor.approve(action["id"], "operator")["action"]
    assert executor.execute(claimed)["action"]["status"] == "succeeded" and remediator.releases["orders"] == "v1"


def test_the_example_cluster_uses_its_profile_and_playbook(examples: Path) -> None:
    from incident_agent.api.system import playbook_for
    from incident_agent.tools.registry import report

    system = importlib.import_module("my_cluster").SYSTEM
    assert "no telemetry profile" not in dict(report(system.environment.loaded, system.connections))["telemetry-mcp"]
    assert set(system.connections["telemetry-mcp"].lookups) == {
        tool.name for toolset in BUILT_IN if toolset.name == "telemetry-mcp" for tool in toolset.tools
    }
    assert "bad_release, wrong_setting, unknown" in system.environment.diagnosis_prompt
    detail = {"service": "deployment/web", "cause_category": "bad_release", "namespace": "shop"}
    planned = playbook_for(system, {"diagnosis_detail": detail})
    assert planned and planned.action == "undo_rollout"
    assert playbook_for(system, {"diagnosis_detail": {**detail, "namespace": "staging"}}) is None


def test_the_example_panel_is_served_with_its_route(examples: Path) -> None:
    import urllib.request

    from incident_agent.api.remediation import RemediationExecutor
    from incident_agent.api.local import start_core_services
    from incident_agent.api.services import server_url
    from incident_agent.api.storage import MemoryStore

    hello = importlib.import_module("my_console").HELLO
    servers = start_core_services(MemoryStore(), "t" * 32, lambda: RemediationExecutor, [hello])
    try:
        base = server_url(servers["console"])
        page = json.loads(urllib.request.urlopen(f"{base}/api/overview").read())
        assert page["extensions"] == [{"name": "hello", "title": "Hello", "module": "/ext/hello/hello.js", "data": {"open": 0}, "failed": False}]
        assert "export function render" in urllib.request.urlopen(f"{base}/ext/hello/hello.js").read().decode()
        request = urllib.request.Request(
            f"{base}/api/ext/hello/greet", b'{"name": "Ada"}', {"Content-Type": "application/json", "Origin": base}
        )
        assert json.loads(urllib.request.urlopen(request).read()) == {"greeting": "Hello Ada"}
    finally:
        for server in servers.values():
            server.shutdown()
            server.server_close()


class Tickets(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        # A source that repeats its credential. No result may hold it.
        self.wfile.write(json.dumps([{"title": "slow", "sent": self.headers["Authorization"]}]).encode())

    def log_message(self, *_: Any) -> None:
        pass


def test_the_example_tool_works_from_another_package(examples: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Everything here follows from the page alone: write the toolset, name it in the setting, and use it."""
    environment = importlib.import_module("my_environment").ENVIRONMENT
    with pytest.raises(ConfigurationError, match="no toolset named tickets"):
        assert environment.loaded
    monkeypatch.setenv("INCIDENT_TOOLSETS", "my_tools:TOOLSET")
    assert "get_tickets" in environment.read_only_tools and "query_metrics" in environment.read_only_tools
    call = {"name": "get_tickets", "arguments": {"service": "orders"}}
    assert RunTools(environment.loaded).run(call) == {
        "degraded": True, "source": "tickets", "error": "tickets source unavailable: TICKETS_URL is not set",
    }
    server = http.server.HTTPServer(("127.0.0.1", 0), Tickets)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("TICKETS_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("TICKETS_TOKEN", "a-long-secret")
    tools = RunTools(environment.loaded)
    assert tools.run(call)["records"] == [{"title": "slow", "sent": "Bearer [removed]"}]
    with pytest.raises(ToolError, match="plain name"):
        tools.run({"name": "get_tickets", "arguments": {"service": "../x"}})
    server.shutdown()
    server.server_close()
    assert tools.run(call)["degraded"] is True


def test_the_example_module_is_valid_javascript(examples: Path) -> None:
    try:
        checked = subprocess.run(
            ["node", "--input-type=module", "--check"], input=(examples / "hello.js").read_bytes(), capture_output=True, check=False
        )
    except FileNotFoundError:
        pytest.skip("Node.js is not installed")
    assert checked.returncode == 0, checked.stderr.decode()
