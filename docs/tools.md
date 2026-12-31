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
| | `check_credentials` | Which workloads of one namespace get the same credential, as [fingerprints](security.md#what-is-hidden) |
| | `find_name_servers` | The services of the cluster that answer DNS |
| | `get_pod_logs` | The last 200 log lines of one pod |
| `telemetry-mcp` | `query_metrics`, `get_firing_alerts` | Prometheus, through an MCP server |
| | `search_logs` | Loki, through an MCP server |
| | `list_traced_services`, `get_traces`, `get_service_dependencies` | Traces, through an MCP server |
| `evidence` | `get_evidence` | A result that this investigation stored. It is always added |

- `kubernetes` runs `kubectl` with the verbs `get`, `describe`, and `logs`. It uses the cluster that `kubectl` is set up for. It never connects to an application.
- The account of the worker needs `get` and `list` for the objects that it may read, and `get` for `pods/log`. It needs no right to change, run, or forward anything. Without `list` for the services of all namespaces, only `find_name_servers` fails. Without `list` for Secrets, `check_credentials` says which ones it did not find.
- `check_credentials` reads definitions only. It does not see a password that a program gets from its arguments, from a file on a volume, or at run time, and it does not try to log in.
- `get_pod_logs` and `search_logs` of a cluster read the first 10,000 characters of each log line. A longer line says that it was cut. Repeats are shown once with their count, and the numbers and long identifiers in them may differ.
- `telemetry-mcp` needs the extra of the same name and a `TelemetryProfile`, which says where the servers are and how they answer. The client speaks MCP over SSE. The profile has no defaults for `path`, where a server answers below `base_url`, and `minutes_argument`, the name of the time window in the lookups, because servers differ in both. Set `refused` when your server starts the text about a wrong query in a fixed way.
- Give the profile to the `connections` of your [`System`](api.md#describe-a-kubernetes-cluster). Without one, the tools of `telemetry-mcp` answer as sources that are down, and the [evidence score](operate.md#evidence-score) is lower.
- Before the first model call, the environment of a cluster reads at most three of the namespaces that the alerts name in their `namespace` label: the objects, the warnings, the recent changes with the newest definitions, the logs of failing and changed workloads, and the error lines of the last five minutes. For the cluster it reads nodes, admission webhooks, and firing alerts. When a server refuses a login, it compares the credentials of that namespace. When the name service fails, or denies a service that exists, it reads the pod and the settings of the name service.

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
