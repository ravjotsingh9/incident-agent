# Changelog

Changes that a user notices, newest first. Versions before 1.0 can change behavior and settings, also in a minor version.

## Unreleased

- **Recording:** `requirements-recording.txt` installs a newer FreezeReplay, which stores each message of a frozen run once. Older recordings still replay.
- **Recording on a cluster:** a pipeline records the agent on incidents that SREGym makes in a temporary Kubernetes cluster.
- **Models:** a request can take 180 seconds and not 45, because a model that thinks can need longer.
- **Grades:** a separate job of that pipeline scores the diagnosis with the judge of SREGym.
- **Pull requests:** that pipeline opens a pull request with the recording and its grade.
- **Benchmark:** a separate pipeline runs the agent on the 17 problems of SREGym Lite, and writes a page that shows where it stands.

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
