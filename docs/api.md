# Public interface

Import only from `incident_agent.api`. Every other module is private and can change at any time. While the version is below 1.0, a change that breaks a name here needs a new minor version, so depend on one, such as 0.4. The package is not on PyPI: install it [from its repository](operate.md#install), and not by its name alone.

| Module | Names |
| --- | --- |
| `api.system` | `System`, `KnownAlert`, `Action`, `Playbook`, `FollowUp`, `UNKNOWN_CAUSE`, `load_system`, `playbook_for`, `action_target`, `expected_effect`, `ConfigurationError` |
| `api.remediation` | `StateDriver`, `HealthProbe`, `RemediationExecutor`, `RemediationLocks`, `recovered`, `serve_remediator` |
| `api.console` | `ConsoleExtension`, `serve_console`, `close_open_work`, `wait_until_clear` |
| `api.tools` | `Tool`, `Toolset`, `ToolContext`, `tool_schema`, `ToolError`, `degraded`, `load_toolsets`, `TelemetryProfile` |
| `api.investigation` | `InvestigationRuntime`, `Environment`, `service_environment`, `KUBERNETES`, `kubernetes_environment`, `Look`, `RoleModels`, `ROLE_MODELS`, `live_models`, `missing_credentials`, `RequestRateLimiter`, `ProviderFailed`, `count_tokens`, `local_task`, `run_with_capture`, `live_capture_path`, `SERVICE_NAME`, `UNTRUSTED_RULE` |
| `api.storage` | `Store`, `MemoryStore`, `build_store`, `migrate` |
| `api.services` | `JsonHandler`, `RequestError`, `require_str`, `serve`, `start_in_thread`, `server_url`, `client_span`, `inject_headers`, `setup_service_tracing`, `load_dotenv`, `load_simple_yaml`, `atomic_write_json` |
| `api.local` | `start_core_services`, `process_one`, `poll_pending`. For tests and trials in one process. With a wrong number in the [settings](operate.md#settings), the first two raise an error before they start anything |

Importing these modules loads no FreezeReplay, OpenTelemetry SDK, Postgres driver, or MCP client. Only `api.remediation` and `api.local` load the remediator. Where a name needs more than this page, its docstring or the comments beside it say how to use it.

The service commands, the [settings](operate.md#settings), the policy file, and the addresses at the end of this page are public too.

## Describe your system

A `System` is data. It holds what the agent may know, and it names every repair that can ever be planned.

```python
# my_system.py
from incident_agent.api.system import UNKNOWN_CAUSE, Action, KnownAlert, Playbook, System

SYSTEM = System(
    name="bookshop",
    services=("web", "orders"),
    # A service, what it depends on, and how. The blast radius follows these to every indirect dependent.
    dependencies=(("web", "orders", "http"),),
    # By alert fingerprint. An alert with the same name matches too. The task then names the service given here.
    # An alert that is not listed keeps its own text.
    known_alerts={"orders-errors": KnownAlert("orders-errors", "orders", "OrdersFailing", "orders_error_ratio", "orders_error_ratio > 0.2")},
    cause_categories=("bad_release", UNKNOWN_CAUSE),
    # What the operator reads before an approval.
    # `settle_seconds` is the longest wait for healthy services before the repair is undone.
    actions={"rollback": Action("Return {service} to its previous release.", settle_seconds=300)},
    # The service at fault and the cause select the repair. Without an entry, nothing is repaired.
    playbooks={("orders", "bad_release"): Playbook("rollback", "orders")},
    # All of these must be healthy before a repair counts.
    health_services=("web", "orders"),
)
```

Set `INCIDENT_SYSTEM=my_system:SYSTEM` for the database setup, the worker, the console, and the remediator, which must be able to import the module. The intake and the notifier read it only when they run without `DATABASE_URL`.

- `environment` replaces the tools, first lookups, and prompts. Without it, the agent reads named services over HTTP. `KUBERNETES` is the one for a [cluster](#describe-a-kubernetes-cluster).
- `connections` says how a toolset reaches its servers, by the name of the toolset. The worker does not start when the environment does not use a named toolset.
- `follow_ups` run a second action that belongs to a repair. The policy must allow it too: its action, its own blast radius, and the cooldown.
- `notes` are remarks from past incidents, which `get_dependencies` shows to the model: `{"id": …, "service": …, "cause": …, "notes": …}`, all text. The model does not get the `cause`.
- `scripted_model` and `offline_records` name functions that answer in place of a model and of telemetry. Use them to try your system without either.

### Change your system

Run the database setup again after a change of `dependencies` or `notes`. It adds new rows, and never changes or deletes a stored one. So a dependency that you removed still counts for the blast radius, and an edited note keeps its old text. Correct those directly in the database, as the owner of the database, and run the setup again:

```sql
DELETE FROM service_dependencies WHERE service = 'web' AND depends_on = 'orders';
DELETE FROM incident_notes WHERE id = 'note-1';
```

### Describe a Kubernetes cluster

```python
# my_cluster.py
import re

from incident_agent.api.investigation import kubernetes_environment
from incident_agent.api.system import Action, Playbook, System
from incident_agent.api.tools import TelemetryProfile

TELEMETRY = TelemetryProfile(
    base_url="http://127.0.0.1:8000",
    # The tool of this package, then your MCP server and the name of its tool.
    lookups={
        "query_metrics": ("prometheus", "query"),
        "get_firing_alerts": ("prometheus", "alerts"),
        "search_logs": ("loki", "search"),
        "list_traced_services": ("jaeger", "services"),
        "get_traces": ("jaeger", "traces"),
        "get_service_dependencies": ("jaeger", "dependencies"),
    },
    # How your server begins an error, what it calls the number of minutes to look back, and where it answers.
    error=re.compile("Error"),
    minutes_argument="minutes",
    path="/{server}/sse",
)

SYSTEM = System(
    name="shop-cluster",
    environment=kubernetes_environment(("bad_release", "wrong_setting")),
    connections={"telemetry-mcp": TELEMETRY},
    actions={"undo_rollout": Action("Return {service} to its previous revision.")},
    playbooks={("deployment/web", "bad_release"): Playbook("undo_rollout", "deployment/web")},
    # The playbooks are for this namespace only.
    playbook_namespace="shop",
    health_services=("deployment/web",),
)
```

- The agent looks first at the namespaces in the `namespace` label of the alerts, at most three, and at that of the main alert before the others. A label that is not a valid namespace is ignored, and so is `all`. Without a label, only the cluster itself is surveyed, and the model must find the namespace.
- The categories go to the environment here, and not to `cause_categories`. `unknown` is added automatically. Use `KUBERNETES` when you have no playbooks.
- Write categories and the objects of playbooks in lower case, an object as `kind/name`. A diagnosis that names the object in another way, such as its pod, selects no playbook.
- Every playbook is for the one `playbook_namespace`, which a cluster with playbooks must have. The diagnosis names the namespace of the object, and it counts only when a list, a get, or a describe showed exactly that kind and name there. A log or an event is not enough. With another one or none, no repair is planned. So `deployment/web` in `staging` never starts a repair of `deployment/web` in `production`. One installation repairs one namespace.
- The console and the notification show the namespace with the request for approval, and your driver gets it as a keyword: `def apply(self, action, service, before=None, namespace="")`. Use it in the command, and put it in the prior values that `restore` needs. A driver that does not take it makes the repair fail before anything changes.

## Repair your system

The agent plans a repair and checks the policy. Only your driver changes anything, and only your start module loads it. So the worker, the console, and the intake hold no code that can change your system.

```python
# my_remediator.py
from incident_agent.api.remediation import RemediationExecutor, RemediationLocks, serve_remediator

from my_system import SYSTEM

releases = {"web": "v7", "orders": "v2-broken"}


class Driver:
    def apply(self, action, service, before=None):
        """Change only what this action owns. Return the prior values, which `restore` gets when the repair fails.

        It may return before the change has taken effect. The agent then waits for healthy services.
        """
        prior = [[service, releases[service]]]
        if before:
            # Stores the prior values first, so a crash in between can be undone. It may refuse.
            before(prior)
        releases[service] = "v1"
        return prior

    def restore(self, prior):
        for service, release in prior:
            releases[service] = release


class Probe:
    def check(self):
        """Every health service must say that it is healthy. A service that is left out counts as unhealthy.

        It is asked every second until then, so it must answer quickly and change nothing.
        """
        return {name: {"healthy": "broken" not in release} for name, release in releases.items()} | {"alerts": []}


def executors(store):
    locks = RemediationLocks()
    return lambda: RemediationExecutor(store, Driver(), Probe(), locks=locks, system=SYSTEM)


if __name__ == "__main__":
    raise SystemExit(serve_remediator(executors))
```

### The time a repair may take

After `apply` returns, the agent asks the probe every second. The repair succeeds with the first answer that shows every health service as healthy and no alert that fires. When the `settle_seconds` of the action end without one, the agent calls `restore`.

- The default is 300 seconds. After a service is healthy, an alert can fire for two more minutes with the default intervals of Prometheus. The rest is for the rollout. A longer limit costs time only when a repair fails, because a wrong change then stays for longer.
- Set it for each action: a few seconds for a switch, or more than the usual time of a slow rollout. `0` checks once.
- A follow-up runs as soon as the health asks for it, and then has the limit of its own action. It never shortens the limit of the first one.
- One repair runs at a time, so another approved one waits. A second repair of the same service is blocked.
- When the remediator stops during the wait, the change stays. The next start checks the health again with a new limit.
- No change starts while the remediator stops. An approved repair that still waited for its turn is requested again at the next start, under the policy of that time. So in `human-approval` mode a person approves it again. After five starts that failed or were cut off, the investigation is closed and the operator is told. A repair of a closed investigation is never requested again.
- When the process ended inside `apply`, before the driver called `before`, the repair is given up as `blocked`, because it is unknown whether something changed. Check the service then.
- A repair in `auto-remediate` mode, and every repair that is checked again after a restart, holds up the search for new work until it has settled. A new diagnosis gets its repair or its request for approval only after that. Approve and Deny still answer.

The [policy](operate.md#policy) decides whether a planned repair may run. `web` depends on `orders`, so a repair of `orders` affects two services, and the default of one would block it. A service that depends on `web` would be a third:

```yaml
# remediation.policy.yaml
mode: human-approval
blast_radius: 2
```

The remediator needs `REMEDIATOR_TOKEN` too. It stops at the start when the database lacks a dependency of your system. Run the database setup with the same `INCIDENT_SYSTEM` first.

## Add a panel to the console

A `ConsoleExtension` adds a section to the page, with its own routes and one JavaScript module. Extensions are not discovered automatically: your start module passes them.

```python
# my_console.py
from pathlib import Path

from incident_agent.api.console import ConsoleExtension, serve_console
from incident_agent.api.services import require_str


def _greet(handler):
    name = require_str(handler.read_json(), "name")
    handler.send_json(200, {"greeting": f"Hello {name}"})


HELLO = ConsoleExtension(
    name="hello",
    title="Hello",
    static_dir=Path(__file__).resolve().parent,
    static_files={"hello.js": "text/javascript; charset=utf-8"},
    module="hello.js",
    routes={("POST", "/greet"): _greet},
    overview=lambda store: {"open": len(store.list_investigations(open_only=True))},
)

if __name__ == "__main__":
    raise SystemExit(serve_console([HELLO]))
```

```javascript
// hello.js
export function render(panel, data, helpers) {
  helpers.syncRows(panel, [
    { key: "open", data: data.open, build: () => helpers.el("p", { text: `${data.open} open` }) },
  ]);
  if (panel.dataset.ready) return;
  panel.dataset.ready = "yes";
  const button = helpers.el("button", { text: "Greet" });
  button.onclick = () => helpers.command(button, "Greeting", "/api/ext/hello/greet", { name: "Ada" }, (body) => body.greeting);
  panel.after(button);
}
```

- Routes are served under `/api/ext/<name>/` and files under `/ext/<name>/`, behind the same checks as the console's own: the host name, the size of a request, and for `POST` also the origin. Only the declared files are served.
- `render(panel, data, helpers)` runs with every refresh of the page. `data` is what `overview` returned.
- `helpers` holds `el` (build an element, always with text and never with HTML), `syncRows` (replace only rows that changed), `command` (send a POST request and show its outcome), `confirmThen` (ask first), and `refresh`.
- A panel that fails says so. The rest of the page still works.
- An extension is trusted code inside the console process.

## HTTP addresses

| Service | Address | Use |
| --- | --- | --- |
| Intake | `POST /webhooks/alerts` | An Alertmanager webhook, or one alert with `alert_id`, `fingerprint`, `service`, `alert_name`, `status`, and `payload`. Only `alert_id` is required there. `202` means stored, or that a resolved alert was not known and there was nothing to store. Alertmanager sends again after `503`. See [the size of a group](#the-size-of-an-alertmanager-group) for its limits. `403` means that the request came from a web page or used a host name that is not in `INTAKE_ALLOWED_HOSTS`, which takes names only, without a port, scheme, or wildcard. A container whose port is published only on the loopback address of its host needs that setting too, against DNS rebinding. `GET /health` accepts every host name |
| Intake | `GET /investigations`, `/investigations/<id>`, `/dependencies/<service>` | Read what is stored. The list is newest first and takes `open=1` for open ones only, `limit` from 1 to 100 (50 by default), and `offset` |
| Every service with a port | `GET /health` | Is the process alive. The console answers `403` when the host name is not local, such as the IP address that a Kubernetes probe sends, unless `CONSOLE_ALLOWED_HOSTS` names it. The intake and the remediator accept every host name |

Every other address, such as those of the console page, `/api/feedback`, and `/approve` and `/deny` of the remediator, is private. The addresses that the agent reads from your telemetry are in [tools.md](tools.md#telemetry-over-http).

### Which alerts start an investigation

- The label `service` names the service of an alert, or else the label `job`. Alerts of one service join its open investigation. An alert with neither label joins only alerts with its own fingerprint.
- An alert of Alertmanager is known by its fingerprint and its `startsAt`. While it keeps firing it is the same alert, so it starts nothing new after its investigation has closed. It must resolve and fire again.
- **Stop investigation** in the console ends a running investigation without a diagnosis. While its alert still fires, later alerts of that service join the stopped one for 10 minutes and start nothing.

### The file of notifications

The notifier adds one JSON object for each line to `NOTIFICATION_STREAM`, with `id`, `investigation_id`, `kind`, `body`, and `created_at` in seconds since 1970. The `kind` is `initial_assessment`, `progress`, `diagnosis`, or `remediation_status`, and `body` always has `investigation_id`, `service`, and `status`. A line can come twice after a crash, with the same `id`.

### The size of an Alertmanager group

One request holds at most 2000 alerts (else `400`) and 1 MiB (1,048,576 bytes, else `413`). A request over a limit is refused as a whole, and Alertmanager does not send it again. By default it puts every alert of a group in one request, so set `max_alerts` on the webhook:

```yaml
receivers:
  - name: incident-agent
    webhook_configs:
      - url: http://127.0.0.1:8081/webhooks/alerts
        max_alerts: 500
```

- The size limit comes first. An alert with the usual Kubernetes labels and annotations takes about 930 bytes, so 1 MiB holds about 1100 of them. 500 leaves 2 KiB for each alert. With larger alerts, set 1,000,000 divided by the bytes of your largest one.
- Alertmanager leaves out the alerts above `max_alerts` and sends only their number, as `truncatedAlerts`. The intake does not store that number, and a service that is only in the alerts left out gets no investigation. To lose less, keep groups small: add the label that names the service to `group_by`.
- A group is stored in one transaction, which took up to 5 seconds for 2000 small alerts, new or resolved, on a local Postgres that held 100,000 alerts. Alertmanager waits for the `group_interval` of the route, 5 minutes by default, or for the `timeout` of the webhook if that is shorter. It has no `timeout` by default. Keep both at 30 seconds or more. A group that is sent again is stored once.
