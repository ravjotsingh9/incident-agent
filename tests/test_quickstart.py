"""The quickstart, run as a reader runs it. Without this test it could break unnoticed."""

from __future__ import annotations

import ast
import os
import re
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from examples.quickstart.__main__ import clean_environment
from tests.conftest import ROOT
from tests.helpers import http
from tests.shared.test_config import NUMBERS, WHOLE

FOLDER = ROOT / "examples" / "quickstart"
COMMAND = [sys.executable, "-m", "examples.quickstart"]
# Settings of another installation, which must not reach the quickstart. Nothing listens on port 9.
OTHER = {
    "INCIDENT_SYSTEM": "no.such:SYSTEM", "DATABASE_URL": "postgresql://127.0.0.1:9/none", "STORE_PATH": "none.json", "ALERT_GROUP_SECONDS": "3600",
    "TELEMETRY_PROFILE": "full-telemetry", "FIXTURE_READS_SERVICES": "0", "REMEDIATOR_URL": "http://127.0.0.1:9", "PROMETHEUS_URL": "http://127.0.0.1:9",
    "HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9", "NO_PROXY": "", "no_proxy": "", "HOST": "0.0.0.0", "INVESTIGATION_TOKEN_CAP": "1",
}


@pytest.fixture
def collector() -> Iterator[list[str]]:
    """The address of a trace collector, then a line for each request that it got."""
    seen: list[str] = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            seen.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    seen.append(f"http://127.0.0.1:{server.server_port}/v1/traces")
    yield seen
    server.shutdown()
    server.server_close()


@pytest.fixture
def running(tmp_path: Path, collector: list[str]) -> Iterator["subprocess.Popen[str]"]:
    # A shell starts a background job with Ctrl-C ignored, and a new process inherits that. A handler here undoes it.
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    # Not a pipe, so output that nobody reads cannot stop the process.
    with (tmp_path / "out.txt").open("w", encoding="utf-8") as output:
        process = subprocess.Popen(COMMAND, cwd=ROOT, env={**os.environ, **OTHER, "JAEGER_OTLP_ENDPOINT": collector[0]}, stdout=output, stderr=subprocess.STDOUT, text=True)
        signal.signal(signal.SIGINT, before)
        yield process
        process.kill()
        process.wait()


def until(found: Any, process: Any, output: Path, seconds: float = 30) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and process.poll() is None:
        result = found()
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError(output.read_text(encoding="utf-8"))


def test_the_quickstart_leads_to_an_approved_repair(running: Any, tmp_path: Path, collector: list[str]) -> None:
    output = tmp_path / "out.txt"
    said = lambda pattern: lambda: re.search(pattern, output.read_text(encoding="utf-8"))  # noqa: E731
    console = until(said(r"\n    (http://127\.0\.0\.1:\d+)\n"), running, output)[1]
    until(said("A repair waits for you"), running, output)
    assert "A SCRIPTED MODEL answers here" in output.read_text(encoding="utf-8")

    [approval] = http("GET", console + "/api/overview")[1]["approvals"]
    investigation, action = approval["investigation"], approval["action"]
    assert investigation["diagnosis"].startswith("Scripted example, not the work of a model")
    # The verifier read all that is cited, and every source answered.
    assert (investigation["confidence"], investigation["confidence_facts"]["degraded_sources"]) == (1.0, [])
    shown = {row["id"]: str(row["payload"]) for row in approval["evidence"]}
    assert len(shown) == 4 and "database_connections: 2" in "".join(shown.values())
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert investigation["diagnosis"].partition(": ")[2] in readme, "the sample in the README"

    headers = {"Content-Type": "application/json", "Origin": console}
    assert http("POST", console + "/api/approve", {"action_id": action["id"]}, headers)[0] == 202
    until(said("The bookshop is healthy again"), running, output)
    detail = http("GET", f"{console}/api/investigations/{investigation['id']}")[1]
    assert (detail["investigation"]["status"], detail["actions"][0]["status"]) == ("closed", "succeeded")

    running.send_signal(signal.SIGINT)
    assert running.wait(10) == 0 and output.read_text(encoding="utf-8").endswith("Stopped.\n")
    assert len(collector) == 1, "traces went to the collector of another installation"


def ended(command: list[str], **settings: str) -> "subprocess.CompletedProcess[str]":
    env = {name: value for name, value in os.environ.items() if not name.startswith(("LLM_", "OPENAI_", "INVESTIGATION_"))}
    return subprocess.run(command, cwd=ROOT, env={**env, **settings}, capture_output=True, text=True, timeout=30, check=False)


@pytest.mark.parametrize(
    ("settings", "problem"),
    [({}, "missing OPENAI_API_KEY for provider openai"), ({"LLM_PROVIDER": "opnai"}, "unsupported LLM provider opnai")],
)
def test_a_real_model_that_cannot_answer_is_refused_in_one_line(settings: dict[str, str], problem: str) -> None:
    done = ended(COMMAND, LIVE_INVESTIGATION="1", **settings)
    assert (done.returncode, done.stdout, done.stderr) == (2, "", f"LIVE_INVESTIGATION=1 needs a model: {problem}\n")


@pytest.mark.parametrize("name", [*(name for name in NUMBERS if name != "ALERT_GROUP_SECONDS"), *WHOLE])
def test_a_wrong_limit_is_refused_in_one_line(name: str) -> None:
    model = {"LIVE_INVESTIGATION": "1", "OPENAI_API_KEY": "made-up", "OPENAI_BASE_URL": "http://127.0.0.1:9"}
    done = ended(COMMAND, **model, **{name: "abc"})
    assert (done.returncode, done.stdout, done.stderr.count("\n")) == (2, "", 1)
    assert done.stderr.startswith(f"{name} must be a ") and done.stderr.endswith("got 'abc'\n")


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ("sys.version_info = (3, 11, 9)", "The quickstart needs Python 3.12 or newer, and this is 3.11."),
        ("find = importlib.util.find_spec; importlib.util.find_spec = lambda name: None if name == 'yaml' else find(name)", "The quickstart needs its packages: python -m pip install -r requirements.txt"),
    ],
)
def test_a_python_that_cannot_run_it_is_told_so_before_the_package_loads(change: str, problem: str) -> None:
    code = f"import importlib.util, runpy, sys; {change}; sys.modules['incident_agent'] = None; runpy._run_module_as_main('examples.quickstart')"
    done = ended([sys.executable, "-c", code])
    assert (done.returncode, done.stdout, done.stderr) == (1, "", problem + "\n")


@pytest.mark.parametrize(
    ("given", "direct"),
    [({}, "127.0.0.1"), ({"no_proxy": "corp.example"}, "corp.example,127.0.0.1"), ({"no_proxy": "*"}, "*")],
)
@pytest.mark.parametrize("live", [False, True])
def test_only_what_a_model_needs_passes_from_the_shell(live: bool, given: dict[str, str], direct: str) -> None:
    model = {"OPENAI_API_KEY": "made-up", "LLM_PROVIDER": "openai", "INVESTIGATION_CALL_CAP": "5"}
    other = {**OTHER, "SLACK_WEBHOOK_URL": "http://a", "CAPTURE_DIR": "/a", "OTEL_EXPORTER_OTLP_ENDPOINT": "http://a", "INCIDENT_TOOLSETS": "a:B"}
    for name in ("NO_PROXY", "no_proxy", "HTTP_PROXY", "http_proxy", "INVESTIGATION_TOKEN_CAP"):
        other.pop(name)
    with patch.dict(os.environ, {"PATH": "/bin", "https_proxy": "http://proxy.example:3128", **model, **other, **given}, clear=True):
        clean_environment(live)
        left = dict(os.environ)
    proxy = {"https_proxy": "http://proxy.example:3128", "no_proxy": direct, "NO_PROXY": direct}
    assert left == {"PATH": "/bin", **proxy, **(model if live else {})}


def test_the_example_uses_only_the_public_interface() -> None:
    names = [
        node.module or ""
        for path in FOLDER.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom)
    ]
    assert not [name for name in names if name.startswith(("incident_agent", "tests")) and not name.startswith("incident_agent.api.")]


def test_the_readme_shows_the_quickstart_before_the_details() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert 0 < readme.index("python -m examples.quickstart") < readme.index("## How it works") < readme.index("docs/operate.md")
    for target in re.findall(r"\]\(([^)#]+)", (FOLDER / "README.md").read_text(encoding="utf-8")):
        assert (FOLDER / target).resolve().is_file(), target
