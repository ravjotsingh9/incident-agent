# Install and operate

How to install the agent, run its services, and set its limits and its repair policy. To see it work first, run the [quickstart](../README.md#quickstart).

## Install

Python 3.12 or newer is needed. The package is not on PyPI, so install it from a clone:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt .
```

`requirements.txt` holds the exact OpenTelemetry versions that the tests use. The package itself accepts a range, so it can be installed beside a project that needs another version.

| Extra | Adds |
| --- | --- |
| `postgres` | The driver for a Postgres store. `requirements.txt` includes it |
| `telemetry-mcp` | A client for telemetry servers that speak MCP |
| `dev` | pytest |

Recording is optional. With [FreezeReplay](https://github.com/ravjotsingh9/FreezeReplay), the worker writes each live run to `CAPTURE_DIR`, and a run can be replayed without a model. To turn recording on, install it next to the agent and start the worker again. Without it, a live run works the same and leaves no recording, and the worker logs that once.

```bash
python -m pip install -r requirements-recording.txt
```

Another project installs a release by its Git tag, which is `v` and the version in `pyproject.toml`:

```bash
python -m pip install "incident-investigation-agent[postgres] @ git+https://github.com/ravjotsingh9/incident-agent.git@v0.5.0"
```

For a build without a tag, make a wheel:

```bash
python -m pip wheel --no-deps --wheel-dir dist .
```

## Run

Each service is its own process, and they share one Postgres database.

| Service | Command | Port |
| --- | --- | --- |
| Database setup | `python -m incident_agent.storage.migrate` | |
| Alert intake | `python -m incident_agent.intake.api` | 8081 |
| Worker | `python -m incident_agent.investigation.worker` | |
| Notifier | `python -m incident_agent.notifications.notifier_service` | |
| Console | `python -m incident_agent.console.console_app` | 8080 |
| Remediator | [Your own start module](api.md#repair-your-system), because only you know how to change your system | 8082 |

Run the database setup first, and again after every new version or change of your system. It only [adds what is missing](api.md#change-your-system). Stop the services before you set up a new version: a worker of the old version would end its open investigations as unresolved. Alertmanager sends its alerts again. The setup creates two roles: one for the remediator, and one for all other services, which cannot write an action, an approval, or a policy check. Point Alertmanager at `POST /webhooks/alerts` of the intake. [Which alerts start an investigation](api.md#which-alerts-start-an-investigation) says how they are grouped.

Set `DATABASE_URL` of each service to that database, such as `postgresql://incident_investigation:PASSWORD@db.example:5432/incidents`. The remediator uses the role `incident_remediation`, and the intake, the worker, the notifier, and the console use `incident_investigation`. A service without it still starts, but it keeps its data in its own memory, where no other running process sees it. The intake then answers `202` to alerts that no worker investigates. Each service that starts this way logs one warning that names `DATABASE_URL`. `STORE_PATH` does not connect services either: a service reads that file only when it starts, and each write replaces the whole file, so the changes of other processes are lost.

The worker closes a diagnosis that has no playbook, so an installation without playbooks needs no remediator.

The console has no login. It listens on `127.0.0.1`, and refuses unknown host names and every change that another site sends. Keep it on a private address.

The alert intake has no login either. It refuses every request with an `Origin` header, which a browser adds when a web page sends data. On `127.0.0.1` it also refuses a host name that is not local, so when a proxy or a container calls it by another name, add that name to `INTAKE_ALLOWED_HOSTS`. Without it, Alertmanager gets `403`, does not send again, and the alert is lost. The intake then logs the warning `refused a request with the unknown host '<name>', see INTAKE_ALLOWED_HOSTS`.

When the intake listens on another address, such as in a container, set `INTAKE_ALLOWED_HOSTS` to its service name. Otherwise a web page can use DNS rebinding to read the stored investigations, also when Docker publishes the port only on `127.0.0.1` of the host. `GET /health` accepts every host name, so a probe that uses an IP address keeps working.

## Settings

Services read these environment variables. The worker also reads a `.env` file in `INCIDENT_HOME`. A variable that is already set wins. The worker, the intake, and the console stop at the start with exit code 2 when a number below is not a number or is out of range, and the log names the setting. The remediator does the same for its `PORT`. Only the worker checks `LLM_REQUESTS_PER_MINUTE`. The quickstart with a real model checks the same numbers as the worker.

| Setting | Meaning | Default |
| --- | --- | --- |
| `INCIDENT_SYSTEM` | Your system, as `module:object` | None |
| `INCIDENT_TOOLSETS` | Toolsets of other packages, as `module:object`, with commas | None |
| `INCIDENT_HOME` | The folder of `.env`, `remediation.policy.yaml`, `capture/`, and `notifications.jsonl` | The current folder |
| `INCIDENT_ENV_FILE` | Another settings file | `.env` in `INCIDENT_HOME` |
| `CAPTURE_DIR` | Where live runs are recorded, when recording is on | `capture` in `INCIDENT_HOME` |
| `HOST`, `PORT` | The address of a service | `127.0.0.1` and the port above |
| `DATABASE_URL` | The Postgres database of a service. Empty counts as not set | A store in the memory of the process, with a warning |
| `STORE_PATH` | A file that keeps the memory store. For trials with one process | None |
| `MIGRATION_DATABASE_URL`, `INVESTIGATION_DB_PASSWORD`, `REMEDIATION_DB_PASSWORD` | The owner's address and the passwords of the two roles. Only the database setup needs them | Required there |
| `ALERT_GROUP_SECONDS` | How long a new investigation waits for related alerts, at most 86400 | 30 |
| `LIVE_INVESTIGATION` | `1` uses a real model. Otherwise the scripted model of your system answers, and the worker does not start when it has none | 0 |
| `FIXTURE_READS_SERVICES` | `1` lets the scripted model read real telemetry | 0 |
| `LLM_PROVIDER` | `openai`, `anthropic`, `xai`, or `gemini` | `openai` |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `XAI_API_KEY`, `GEMINI_API_KEY` | The key of that provider | Required for a live run |
| `OPENAI_BASE_URL`, `ANTHROPIC_BASE_URL`, `XAI_BASE_URL`, `GEMINI_BASE_URL` | Another address of the provider. With `OPENAI_BASE_URL`, a local server needs no key | The provider's own |
| `LLM_ASSESS_MODEL`, `LLM_SUBAGENT_MODEL`, `LLM_LEAD_MODEL`, `LLM_VERIFIER_MODEL` | The model of each role | In `incident_agent/shared/config.py` |
| `LLM_REQUESTS_PER_MINUTE` | Most model requests in one minute, a whole number above 0. It counts for each worker process, so two workers send up to twice as many. Keep the sum below the limit of your provider | 10 |
| `INVESTIGATION_CALL_CAP` | Most model requests for one investigation, retries included | 30 |
| `INVESTIGATION_TOKEN_CAP` | Most tokens | 60000 |
| `INVESTIGATION_COST_CAP` | Most cost. It works only when a rate below is set, and 0 turns it off | 5.0 |
| `LLM_COST_PER_1K_INPUT`, `LLM_COST_PER_1K_OUTPUT` | The price of 1000 tokens | 0.0 |
| `INVESTIGATION_SUBAGENT_CAP` | Most theories that are checked, all in parallel. 0 counts as 1 | 3 |
| `INVESTIGATION_ASSESS_SECONDS`, `INVESTIGATION_DIAGNOSIS_SECONDS` | Time limits of the first assessment and of the whole investigation, both from the start of an attempt, with its first lookups. At either one the investigation ends as `budget_stopped`. With a scripted model, a late assessment is only marked `late`. A retry after an error starts them again | 60, 300 |
| `INVESTIGATION_PROGRESS_SECONDS` | The least time between two progress updates of one investigation. One more comes before the verifier starts | 180 |
| `INVESTIGATION_COMPACTION_CHARS` | Length of a conversation at which old results are shortened | 40000, and 160000 for a cluster |
| `WORKER_ID` | The name of a worker in the database | Host and process |
| `REMEDIATOR_URL` | Where the console finds the remediator, such as `http://127.0.0.1:8082` | Required for Approve and Deny |
| `REMEDIATOR_TOKEN` | Shared by the console and the remediator only. At least 16 characters | Required there |
| `CONSOLE_ALLOWED_HOSTS` | More host names that the console accepts, with commas | None |
| `INTAKE_ALLOWED_HOSTS` | More host names that the alert intake accepts, with commas. Names only: no port, scheme, or wildcard. On an address other than loopback, the intake checks the host name only when this is set | None |
| `TRACE_VIEWER_URL` | Links from the console to traces | `http://localhost:16686` |
| `JAEGER_OTLP_ENDPOINT` | Where traces are sent, used exactly as given, such as `http://127.0.0.1:4318/v1/traces` | None |
| `SERVICE_ROLE` | The name of the tracer that records repairs. It does not change the service name in the traces | The name of the package |
| `SLACK_WEBHOOK_URL` | Also sends updates to Slack. Only the notifier needs it | None |
| `NOTIFICATION_STREAM` | A file with every update | `notifications.jsonl` in `INCIDENT_HOME` |

The tools have [their own settings](tools.md#settings).

## Policy

The remediator reads `remediation.policy.yaml` in `INCIDENT_HOME` before each repair and each approval. Without that file no repair starts.

The file must be correct as a whole. Invalid YAML, an unknown or repeated key, an unknown mode, a number out of range, or an `allowlist` that is not a list of names is an error that names the key or the line. The remediator does not start with such a file. When the file becomes wrong later, no repair starts and Approve fails, and the remediator logs the error. In both cases an investigation that needs a repair gets five tries in about 20 seconds. Then it is closed with a notification, and a corrected file does not open it again. Deny still works, and a repair that already started is still finished or undone.

| Key | Meaning | Default |
| --- | --- | --- |
| `mode` | `human-approval` waits for a person. `auto-remediate` runs an action when every check passes, and is experimental. `dry-run` changes nothing | `dry-run` |
| `confidence_floor` | The least [evidence score](#evidence-score) of a verified diagnosis, from 0 to 1 | 0.7 |
| `cooldown_seconds` | The least time between the starts of two repairs of one service. A repair that has not finished blocks another one of its service for longer | 30 |
| `blast_radius` | Most services that an action may affect: its target and every service that depends on it, directly or through other services. Each service counts once. The limit also covers a follow-up action, which is counted by itself. 0 blocks every action. A repair of a service that others depend on needs a value above 1, and a value that was chosen for direct dependents only may be too low. The reason of a blocked repair gives the count and the names. For a blocked follow-up, the audit log gives them | 1 |
| `allowlist` | The actions that may run, as a YAML list. An empty list allows none | Every action of your system |

After a repair, the health probe must report every health service as healthy and no firing alert before the [time limit of the action](api.md#the-time-a-repair-may-take) ends, 5 minutes by default. Otherwise the change is undone. A probe that keeps raising an error counts as not healthy.

### Evidence score

The console shows an evidence score from 0 to 1 beside each diagnosis. It counts how much evidence there is. **It is not a probability**, so 1.00 does not mean that the diagnosis is right. The stored field is called `confidence`. The score adds up:

- 0.5 for a diagnosis that cites evidence. Without any, the score is 0.
- 0.3 times the share of the cited results that the verifier read.
- 0.2 times the number of different tools with a cited result that holds data, divided by 3. More than 3 count as 3. A result holds none when its source was down, the lookup failed or was refused, or nothing was found by that name. The finding of a subagent can be cited, but it is no tool.
- Minus 0.2 when a source was down.

When the verifier read everything that is cited:

| Tools | All sources answered | A source was down |
| --- | --- | --- |
| 1 | 0.87 | 0.67 |
| 2 | 0.93 | 0.73 |
| 3 or more | 1.00 | 0.80 |

So the default `confidence_floor` of 0.7 stops little: mostly a diagnosis that rests on one tool while a source was down. A floor of 0.9 also asks for two tools and for no source that was down. The verdict of the verifier, the other checks, and the person who approves matter more than this number.
