# Changelog

Changes that a user notices, newest first. Versions before 1.0 can change behavior and settings, also in a minor version.

## 0.5.0

- **Cluster tools:** `check_cache_login` is gone, and no tool connects to an application now. Remove `create` for `pods/portforward` from the role of the worker. `check_credentials` compares the credentials of clients and servers of any kind, and `find_name_servers` finds the DNS of any distribution.
- **Changed pods:** the added container of a service mesh in a healthy pod is no finding, and the agent treats a changed pod as a lead and not as the fault.
- **Telemetry profile:** `path` and `minutes_argument` have no default now. To keep the old behavior, set `path="/{server}/sse"`, `minutes_argument="last_n_minutes"`, and `refused="Query failed:"`.
- **Recording:** `requirements-recording.txt` installs a newer FreezeReplay, which stores each message of a frozen run once. Older recordings still replay.
- **Recording on a cluster:** a pipeline records the agent on incidents that SREGym makes in a temporary Kubernetes cluster. You choose one of the problems of SREGym Lite.
- **Models:** a request can take 180 seconds and not 45, because a model that thinks can need longer.
- **Grades:** a separate job of that pipeline scores the diagnosis with the judge of SREGym. The README lists the scores.

## 0.4.0

The first public release.

- **Alerts:** an intake for Alertmanager webhooks, which joins related alerts into one investigation.
- **Investigation:** a worker that collects evidence with read-only tools and writes a diagnosis that cites it. A verifier then reads the cited evidence.
- **Tools:** named services over HTTP, Kubernetes, and Prometheus, Loki, and traces through MCP servers. A package can add its own.
- **Models:** OpenAI, Anthropic, xAI, and Gemini, with limits for requests, tokens, cost, and time.
- **Repair:** a separate remediator with a policy, approval by a person, a health check, and rollback. The default policy mode is `dry-run`.
- **Console:** investigations, evidence, policy checks, and approvals on a local web page.
- **Notifications:** updates to a file and to Slack.
- **Storage:** Postgres, with separate database roles for investigation and repair.
- **Recording:** live runs can be recorded and replayed with FreezeReplay, which is optional.
- **Quickstart:** `python -m examples.quickstart` runs one sample incident without a model key, a database, or a cluster.
