# Investigation tools

A tool only reads. A repair is never a tool: it is an action of your [`System`](api.md#describe-your-system), and the remediator runs it. Tools come in toolsets, and an environment names the toolsets of a run.

Every supported tool is part of this package.

| Toolset | Tool | Reads |
| --- | --- | --- |
| `services` | `query_metrics` | Metrics of one service, or a PromQL query |
| | `search_logs` | Log records of one service |
| | `get_exceptions` | Recent exceptions of one service |
| | `get_recent_changes` | Recent deploys and config changes of one service |
| | `get_commit_diff` | The diff of one commit |
| | `get_dependencies` | What a service depends on, and notes from the past |
| `kubernetes` | `list_resources`, `get_resource`, `describe_resource` | Objects. Values of Secrets, and values whose name looks like a credential, are shown as [fingerprints](security.md#what-is-hidden) |
| | `get_events` | Events, newest first |
| | `list_recent_changes` | What was created or edited last |
| | `check_pods` | What the last rollout of each workload changed, pods compared with what defines them, and why a container is not ready |
| | `check_cache_login` | Whether one Redis or Valkey pod demands a password. It sends one `PING`, once in an investigation |
| | `get_pod_logs` | The last 200 log lines of one pod |
| `telemetry-mcp` | `query_metrics`, `get_firing_alerts` | Prometheus, through an MCP server |
| | `search_logs` | Loki, through an MCP server |
| | `list_traced_services`, `get_traces`, `get_service_dependencies` | Traces, through an MCP server |
| `evidence` | `get_evidence` | A result that this investigation stored. It is always added |

- `kubernetes` runs `kubectl` with the verbs `get`, `describe`, and `logs`. It uses the cluster that `kubectl` is set up for. `check_cache_login` also runs `kubectl port-forward` to port 6379 of the pod. The agent uses it automatically when errors name a cache.
- The account of the worker needs `get` and `list` for the objects that it may read, `get` for `pods/log`, and `create` for `pods/portforward`. Without the last one, only `check_cache_login` fails, as a source that is down. The right to forward a port reaches every port of the pods that it covers, so leave it out if that is too much.
- `get_pod_logs` and `search_logs` of a cluster read the first 10,000 characters of each log line. A longer line says that it was cut. Repeats are shown once with their count, and the numbers and long identifiers in them may differ.
- `telemetry-mcp` needs the extra of the same name and a `TelemetryProfile`, which says where the servers are and how they answer. The client speaks MCP over SSE at `<base_url>/<server>/sse`, and `path` of the profile changes that.
- Give the profile to the `connections` of your [`System`](api.md#describe-a-kubernetes-cluster). Without one, the tools of `telemetry-mcp` answer as sources that are down, and the [evidence score](operate.md#evidence-score) is lower.
- Before the first model call, the environment of a cluster reads at most three of the namespaces that the alerts name in their `namespace` label: the objects, the warnings, the recent changes with the newest definitions, the logs of failing and changed workloads, and the error lines of the last five minutes. For the cluster it reads nodes, admission webhooks, and firing alerts, and the name service when names fail.

## Settings

The `services` toolset reads these. Your system names the services.

| Setting | Source | Default |
| --- | --- | --- |
| `PROMETHEUS_URL` | Metrics | `http://127.0.0.1:9090` |
| `LOGS_URL` | Logs | `http://127.0.0.1:3101` |
| `SENTRY_URL` | Exceptions | `http://127.0.0.1:9001` |
| `CHANGE_HISTORY_URL` | Changes | `http://127.0.0.1:8086` |
| `GIT_LOCAL_URL` | Commits | `http://127.0.0.1:8087` |
| `TELEMETRY_PROFILE` | `full-telemetry` reads logs and exceptions from the next two, `basic` from the two above | `basic` |
| `LOKI_URL`, `GLITCHTIP_URL` | Logs and exceptions of that profile | `http://127.0.0.1:3100`, `http://127.0.0.1:9002` |

## Telemetry over HTTP

The `services` toolset sends `GET` requests and expects JSON. Only metrics use a standard interface. `LOKI_URL` and `GLITCHTIP_URL` are asked for `/logs` and `/exceptions` in the same form as the two above, not with the interface of Loki or GlitchTip itself. Put a small service in front of your logs, exceptions, changes, and repository that answers like this:

| Request | Answer |
| --- | --- |
| `PROMETHEUS_URL/api/v1/query?query=…` | The answer of Prometheus. Without a query from the model, it asks for `<service>_p95_ms`, `<service>_error_ratio`, and `<service>_healthy` |
| `LOGS_URL/logs?service=…&query=…` | `{"records": […]}` |
| `SENTRY_URL/exceptions?service=…` | `{"records": […]}` |
| `CHANGE_HISTORY_URL/changes?service=…` | `{"records": […]}`. A record with a `commit_sha` lets the agent read the diff. `occurred_at` must be a number, seconds since 1970, or be left out. Text there, such as an ISO date, ends the investigation with an error. The agent reads the diff of the newest one first |
| `GIT_LOCAL_URL/diff?sha=…` | The commit, in any JSON form |

Each record is an object with a `service` key. Records of another service are ignored. `404` means that there is no such record, and `400` or `422` that the query is wrong. Any other failure counts as an outage. The model sees it, and the operator is told. After two failures in a row, a source is not asked again in that run. A request waits two seconds.

## Add a tool

Write the reading and declare the rest. The agent checks names and arguments, stores each result as evidence, splits long results into pages, counts limits, and turns an error into an outage that the model sees.

```python
# my_tools.py
import json
import urllib.request

from incident_agent.api.tools import Tool, ToolContext, ToolError, Toolset, tool_schema


def get_tickets(context: ToolContext, service: str) -> dict:
    if "/" in service:
        # The call is wrong. The model reads this text and can correct it.
        raise ToolError("service must be a plain name")
    request = urllib.request.Request(
        f"{context.settings['TICKETS_URL']}/tickets/{service}",
        headers={"Authorization": f"Bearer {context.settings.get('TICKETS_TOKEN', '')}"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return {"source": "tickets", "service": service, "records": json.load(response)}


def check(context: ToolContext) -> str:
    """An empty text, or the reason why this toolset cannot run here."""
    return "" if context.settings.get("TICKETS_URL") else "TICKETS_URL is not set"


TOOLSET = Toolset(
    name="tickets",
    description="Open tickets of one service.",
    tools=(
        Tool(
            name="get_tickets",
            description="Read the open tickets about one service.",
            parameters=tool_schema(["service"], service={"type": "string", "description": "The name of the service."}),
            source="tickets",
            run=get_tickets,
        ),
    ),
    check=check,
    settings=("TICKETS_URL", "TICKETS_TOKEN"),
)
```

Then let an environment use it:

```python
# my_environment.py
from dataclasses import replace

from incident_agent.api.investigation import service_environment

ENVIRONMENT = replace(service_environment(("web", "orders"), ("bad_release", "unknown")), toolsets=("services", "tickets"))
```

**From your own package:** set `INCIDENT_TOOLSETS=my_tools:TOOLSET` for the worker, and give the environment to your `System`. A toolset never loads because it is installed. It runs inside the worker, so it is trusted code.

**In this package:** put the module in `incident_agent/tools/`, and add one line to `BUILT_IN` in `incident_agent/tools/registry.py`. Add its credentials to no other service than the worker.

A tool is refused at the start when it has no valid name or description, when its effect is not `read`, when its parameters are not a closed JSON schema, or when its name is already taken.

### Checklist

- [ ] It changes nothing, for any arguments. No shell runs, and an argument cannot become a flag, a path, or a query of another kind.
- [ ] Every variable that it reads is in `settings`. The values of names with KEY, TOKEN, SECRET, or PASSWORD are then removed from results, when they have 8 characters or more.
- [ ] A wrong call raises `ToolError` with a text that helps the model. An outage raises any other error.
- [ ] It returns a top-level `error` only when the lookup failed. Such a result adds no source to the evidence score, even if it also holds data.
- [ ] It has a time limit, and it returns the newest and most useful part first.
- [ ] `check` says why it cannot run here, without a slow request.
- [ ] Tests cover a good answer, a wrong call, an outage, and an argument that tries to escape. In this package, the contract test in `tests/tools/test_contract.py` covers every tool automatically.
- [ ] It is in the table at the top of this page.
