# architecture Specification

## Purpose
Documents the current architecture of the incident investigation agent: how alerts enter, how work is stored and claimed, how an investigation runs, and which surfaces and invariants keep investigation separate from repair.

## Requirements

### Requirement: Separate processes share one store
The agent SHALL run as separate processes for schema setup, alert intake, investigation, notification, the console, and remediation. Those processes SHALL share one Postgres database, which needs no extension. A process without `DATABASE_URL` SHALL keep its data in its own memory and SHALL log one warning that names `DATABASE_URL`.

#### Scenario: Migrated database is shared
- GIVEN a database that the setup process has migrated
- WHEN the intake, worker, notifier, and console start with that `DATABASE_URL`
- THEN each process reads and writes the same stored investigations

#### Scenario: Memory store stays local
- GIVEN a service started with no `DATABASE_URL`
- WHEN that service stores an investigation
- THEN another running process does not see that investigation
- AND the service logs one warning that names `DATABASE_URL`

### Requirement: Alert intake records work before it answers
The intake SHALL accept an Alertmanager webhook or one direct alert at `POST /webhooks/alerts`. It SHALL validate the whole payload, store every firing alert, mark every stored alert that resolved, and then return `202 Accepted`. A repeated `alert_id` SHALL NOT open a second investigation. A malformed body SHALL return a 400-level status. A store failure SHALL return `503` and SHALL store none of the payload.

#### Scenario: New alert is queued
- GIVEN a valid alert payload with a new `alert_id`
- WHEN a client posts it to `/webhooks/alerts`
- THEN the response status is `202 Accepted`
- AND an investigation for that alert is stored

#### Scenario: Duplicate delivery is idempotent
- GIVEN an alert that was already accepted
- WHEN the same `alert_id` is posted again
- THEN the response status is `202 Accepted`
- AND no second investigation is opened for that `alert_id`

#### Scenario: Invalid JSON is refused
- GIVEN a request body that is not JSON
- WHEN it is posted to `/webhooks/alerts`
- THEN the response status is 400
- AND no alert is stored

### Requirement: Related alerts share one open investigation
An alert SHALL join the open investigation of its service, or of its fingerprint when it names no service, or open one when none is open. A new investigation SHALL wait `ALERT_GROUP_SECONDS` (30 by default, at most one day) so related alerts can join. Concurrent alerts of one service SHALL open at most one. A resolved alert SHALL NOT open one. For 10 minutes after an operator stopped an investigation whose alert still fires, later alerts SHALL join it.

#### Scenario: Two alerts of one service join
- GIVEN an open investigation for a service
- WHEN another alert of that service arrives with a different fingerprint
- THEN that alert attaches to the open investigation
- AND no second investigation is started

#### Scenario: Resolved alert with no investigation
- GIVEN no open investigation for the fingerprint
- WHEN a resolved alert arrives
- THEN the response status is `202 Accepted`
- AND no investigation is queued

### Requirement: Intake refuses browser requests
Only programs SHALL call the alert intake. The intake SHALL refuse a request that has an `Origin` header. On a loopback address, or when `INTAKE_ALLOWED_HOSTS` is set, it SHALL also refuse a `Host` that is neither local nor listed there. `GET /health` SHALL accept every host name.

#### Scenario: A web page posts an alert
- GIVEN a request to `/webhooks/alerts` that includes an `Origin` header
- WHEN the intake handles it
- THEN the response status is 403
- AND nothing is stored

### Requirement: Postgres is the durable queue
Accepted investigations SHALL remain queued across process restarts until a worker claims them. A claim SHALL have a unique owner and a lease. A worker SHALL renew that lease while it runs, and SHALL NOT write results after it loses the lease. A retryable failure SHALL return the investigation to the queue. After three attempts it SHALL end as `unresolved`.

#### Scenario: Restart before claim
- GIVEN an accepted investigation that no worker has claimed
- WHEN the intake process restarts
- THEN the investigation is still available to claim

#### Scenario: Stale worker cannot write
- GIVEN a worker whose lease expired and whose investigation was claimed by another worker
- WHEN the first worker stores a diagnosis
- THEN the write is refused

### Requirement: Postgres connection recovery
The Postgres store SHALL test a pooled connection before each transaction and SHALL replace one whose session ended. Its pool SHALL hold at most 8 connections. A call SHALL raise `StoreUnavailable` after 3 seconds when the server gives no connection, and after 10 seconds when all 8 are in use. After such a failure, a later call SHALL fail at once while the server still refuses connections. The store SHALL NOT repeat work after its transaction began, and SHALL report a failed commit as an error.

#### Scenario: Idle sessions ended
- GIVEN a Postgres store whose idle sessions were all terminated while the server accepts connections
- WHEN a caller reads from the store
- THEN the read succeeds on a new connection

#### Scenario: Session ends inside a transaction
- GIVEN a transaction that has changed a row
- WHEN its session is terminated before the commit
- THEN the caller gets an error and the change is not stored
- AND the work is not repeated and the connection is not used again

#### Scenario: Server is away
- GIVEN a store whose Postgres server is stopped
- WHEN a caller reads from the store
- THEN the call raises `StoreUnavailable` after about 3 seconds
- AND a read succeeds after the server accepts connections again

### Requirement: Schema changes are numbered migrations
Schema changes SHALL be numbered migrations that the setup process applies once, in order. Services SHALL NOT change the schema at startup. A Postgres store SHALL refuse to start when the recorded schema version does not match the code.

#### Scenario: Service start does not migrate
- GIVEN a migrated database
- WHEN several services start at the same time
- THEN none of them runs a schema change

### Requirement: Memory and Postgres stores share one contract
The memory store and the Postgres store SHALL implement the same operations, parameters, and results. Both SHALL replace each NUL and each lone surrogate in stored text with U+FFFD, and SHALL leave ids unchanged. Public investigation reads SHALL omit `lease_token` and `trace_context`.

#### Scenario: Both stores return the same alert fields
- GIVEN an accepted alert with a fingerprint
- WHEN each store is asked for the alerts of that investigation
- THEN each alert includes that fingerprint

#### Scenario: Detail read hides lease fields
- GIVEN an investigation that has a lease token and stored trace context
- WHEN a client reads that investigation from the intake API
- THEN the response omits `lease_token` and `trace_context`

### Requirement: Worker claims one investigation at a time
The investigation worker SHALL poll the queue, claim one investigation, and run the investigation loop. It SHALL stop its poll loop on SIGTERM or SIGINT. The worker SHALL hold no remediation driver and no remediator credentials. A supported diagnosis with a playbook SHALL be left as `remediation_pending`. A supported diagnosis with no playbook SHALL close with no action.

#### Scenario: Diagnosis with a playbook waits for repair
- GIVEN a supported diagnosis whose service and cause category have a playbook
- WHEN the worker finishes the investigation
- THEN its status is `remediation_pending`

#### Scenario: Diagnosis without a playbook closes
- GIVEN a supported diagnosis without a playbook
- WHEN the worker finishes the investigation
- THEN its status is `closed`
- AND no remediator is required

### Requirement: Investigation loop has fixed phases
An investigation SHALL collect a standard set of evidence, then run assessment, bounded subagents, the lead, and a separate verifier. Live subagents SHALL run concurrently up to `INVESTIGATION_SUBAGENT_CAP` (3 by default). Each subagent SHALL test one competing hypothesis with one model turn and no tools. The lead SHALL have at most two lookup turns before its first diagnosis, and at most eight for a cluster.

#### Scenario: Phases run in order
- GIVEN a claimed investigation
- WHEN the worker runs it
- THEN evidence is stored before the first model call
- AND assessment, subagents, the lead, and the verifier run after that evidence

#### Scenario: Subagents stay within the cap
- GIVEN an environment with more hypotheses than the subagent cap
- WHEN the worker starts hypothesis work
- THEN at most the configured number of subagents run
- AND each finding is stored as evidence the lead can cite

### Requirement: Contradicted diagnosis returns to the lead
When the verifier returns `contradicted` and budget remains, the lead loop SHALL run once more before a final verifier pass.

#### Scenario: Contradicted verdict continues the lead
- GIVEN a first verifier verdict of `contradicted` and remaining budget
- WHEN the investigation continues
- THEN the lead loop runs again
- AND the verifier evaluates the updated diagnosis

### Requirement: Verifier must read cited evidence
The verifier SHALL return exactly one of `supported`, `contradicted`, or `unresolved`. It MAY call only `get_evidence`, and only with a handle from the frozen evidence pack of that investigation. A `supported` verdict SHALL stand only after the verifier has read every cited handle whose source was not down. Confidence SHALL be computed from recorded evidence facts, not supplied by the model.

#### Scenario: Supported verdict after reading citations
- GIVEN a diagnosis that cites stored handles whose sources answered
- WHEN the verifier reads those handles and returns `supported`
- THEN the investigation is stored as diagnosed with verdict `supported`

#### Scenario: Unread citation is not supported
- GIVEN a diagnosis that cites two answered lookups
- WHEN the verifier reads one of them and returns `supported`
- THEN the diagnosis is not stored as supported

#### Scenario: Foreign handle is refused
- GIVEN a frozen pack that contains `ev-1` and a store that also contains `ev-2`
- WHEN the verifier calls `get_evidence` with `ev-2`
- THEN the lookup is refused

### Requirement: A diagnosis must cite answered evidence
A diagnosis that cites no stored handle, or that cites only lookups that failed, SHALL NOT be stored as supported. A lookup failed when its source was down, its query was rejected, its command failed, or its call was refused. It SHALL add no source to the evidence score. An object that is not found is an answer, but adds no source either.

#### Scenario: Only a rejected query is cited
- GIVEN a diagnosis that cites one query that the metrics server rejected
- WHEN the verifier reads it and returns `supported`
- THEN the verdict is not stored as `supported`

#### Scenario: No citation is not supported
- GIVEN stored evidence and a diagnosis that names no handle
- WHEN the verifier finishes
- THEN the verdict is not stored as `supported`

### Requirement: Budgets stop every phase
Each investigation SHALL stop when its token, cost, model-call, or diagnosis-time cap is reached. The default caps SHALL be 60000 tokens, 30 model calls, cost 5.0, and 300 seconds for diagnosis. Near the call cap the lead SHALL stop collecting evidence and keep calls for the diagnosis and the verifier. A retry SHALL continue the tokens, cost, and calls already spent.

#### Scenario: Call cap ends the investigation
- GIVEN an investigation that has sent its configured number of model requests
- WHEN the worker attempts another one
- THEN no request is sent
- AND the recorded outcome names the model call cap

### Requirement: A wrong number stops a service at its start
The worker, the intake, and the console SHALL check their settings that are numbers before they start work, and the remediator SHALL check its port. A value that is not a finite number, or is out of range, SHALL stop the service with exit code 2 and a log that names the setting. `LLM_REQUESTS_PER_MINUTE` (10 by default) SHALL limit the model requests of each worker process.

#### Scenario: A cap with a unit
- GIVEN `INVESTIGATION_TOKEN_CAP` set to `60k`
- WHEN the worker starts
- THEN it stops with exit code 2 before it claims an investigation
- AND the log names `INVESTIGATION_TOKEN_CAP`

#### Scenario: A wrong limit in one process
- GIVEN `INVESTIGATION_TOKEN_CAP=abc`
- WHEN the quickstart starts with a real model, or a program calls `api.local.process_one`
- THEN it is refused with an error that names the setting, and no investigation is claimed

### Requirement: Investigation tools only read
Every investigation tool SHALL declare effect `read`. The registry SHALL refuse a tool with any other effect. A repair SHALL be an action of the remediator and SHALL NOT be offered to the model. A call to a tool that is not in the run SHALL be refused and SHALL change nothing.

#### Scenario: Model asks for a repair
- GIVEN a model that calls a remediation action as if it were a tool
- WHEN the loop handles the call
- THEN the call is refused
- AND the target system is unchanged

#### Scenario: Write tool is refused at load
- GIVEN a toolset with a tool whose effect is not `read`
- WHEN that toolset is registered
- THEN the service stops with an error that names the tool

### Requirement: Tool credentials stay in the process
Tool settings and credentials SHALL come from the process environment, not from model arguments. A tool result SHALL NOT contain a credential of 8 characters or more.

#### Scenario: Source repeats a credential
- GIVEN a source whose error text holds the credential of the toolset
- WHEN the tool returns the error
- THEN the result does not hold that credential

### Requirement: Toolsets load only when named
A run SHALL offer the tools of the toolsets that its environment names, plus `get_evidence`. Built-in toolsets SHALL include `evidence`, `services`, `kubernetes`, and `telemetry-mcp`. A toolset of another package SHALL load only when `INCIDENT_TOOLSETS` names it.

#### Scenario: Unconfigured package toolset stays unloaded
- GIVEN an installed package with a toolset and no setting that names it
- WHEN the worker starts
- THEN that toolset is not loaded

#### Scenario: Unknown tool is refused
- GIVEN a run whose environment does not include a tool
- WHEN the model asks for that tool
- THEN the request is refused

### Requirement: A Kubernetes investigation starts where the alert fired
The task of an investigation SHALL hold every distinct valid namespace in the `namespace` labels of its alerts, that of the primary alert first. A value that is not a valid namespace, and the value `all`, SHALL be ignored. A run SHALL use the connections of the configured system for its toolsets.

#### Scenario: Alert names a namespace
- GIVEN a system for Kubernetes and an alert with the label `namespace: shop`
- WHEN the worker investigates it
- THEN the pods, events, and recent changes of `shop` are read before the first model call

#### Scenario: Label is no namespace
- GIVEN an alert whose `namespace` label is `--all-namespaces`
- WHEN the worker investigates it
- THEN no cluster command holds that value

### Requirement: A repair stays in the namespace of its playbooks
A system with playbooks for a cluster SHALL name the one namespace that they are for. The diagnosis of a cluster SHALL hold the namespace of the object at fault only when a list, a get, or a describe showed exactly that kind and name there. Text in a log, an event, or an error SHALL NOT count. A missing or different namespace SHALL select no playbook and SHALL block a requested repair. The driver, the approval in the console, and the notification SHALL get the namespace.

#### Scenario: Same workload name in another namespace
- GIVEN playbooks for the namespace `production`
- WHEN `deployment/web` fails in `staging`
- THEN the investigation closes without a repair

#### Scenario: Namespace that was not read
- GIVEN a diagnosis that names a namespace in which the object was never read
- WHEN the diagnosis is stored
- THEN its namespace is empty and no playbook is selected

### Requirement: Kubernetes tools only read the cluster
Kubernetes tools SHALL use `kubectl` with the verbs `get`, `describe`, and `logs`. They SHALL run without a shell. They SHALL open no connection to an application. Secret values SHALL be shown as fingerprints.

#### Scenario: Change command is refused
- GIVEN a model that asks for a tool such as `delete_resource`
- WHEN the runtime handles the request
- THEN the request is refused
- AND no cluster command runs

### Requirement: A cluster investigation assumes no product and no distribution
The lookups before the first model call SHALL depend on what the cluster shows, and not on the name of a product or of a component of one distribution. When a server refuses a login, the credentials of the namespace SHALL be compared as fingerprints. When the name service fails, or denies a service that exists, it SHALL be found by its port. A tool SHALL report what it read, and SHALL NOT say which object is at fault.

#### Scenario: Any server refuses a login
- GIVEN a log line about a refused login from a database, a queue, or a cache
- WHEN the namespace is surveyed
- THEN the result shows which workloads hold the same credential, and no value

#### Scenario: The name service has another name
- GIVEN a cluster whose name service is not in `kube-system`
- WHEN the name of an existing service cannot be resolved
- THEN the settings of that name service are read

#### Scenario: A healthy pod with the container of a service mesh
- GIVEN a ready pod with one container that its workload does not define
- WHEN the pods are compared with their definitions
- THEN that container is no finding

### Requirement: Kubernetes tools hide named credentials
In every Kubernetes tool, a value SHALL be hidden when the name of its entry, its ConfigMap key, or its line in the text of a ConfigMap looks like a credential. In doubt, the tool SHALL hide more than the value. Equal values SHALL have equal fingerprints within one run. Logs and events are not cleaned, and `docs/security.md` SHALL say so.

#### Scenario: A password in a pod template
- GIVEN a deployment with the literal `env` value `DB_PASSWORD`
- WHEN a tool reads, describes, or compares the deployment or its pods
- THEN the result holds a fingerprint and not the value

#### Scenario: A credential in a custom resource
- GIVEN a custom resource with an entry named `db-password` whose value is a list
- WHEN a tool reads or describes it
- THEN neither result holds a part of the value

### Requirement: A log line cannot hold a worker
The time to shorten the log text of a cluster SHALL grow linearly with its length. A line longer than 10,000 characters SHALL be cut, and the result SHALL say so.

#### Scenario: One line of a million letters
- GIVEN a pod that wrote one line of 1,000,000 letters
- WHEN a tool reads its logs
- THEN the result holds the start of that line and says that it was cut
- AND the worker keeps its lease

### Requirement: Investigation runtime accepts injected runners
`InvestigationRuntime` SHALL accept a model as `llm=` and a tool runner as `tool_runner=`. Without `llm=` it SHALL use the scripted model and the offline records of the system. Without `tool_runner=` it SHALL use the read-only tools of the environment. For a live run, the worker SHALL pass the configured model.

#### Scenario: Live run uses the configured model
- GIVEN a worker with `LIVE_INVESTIGATION=1`
- WHEN it runs an investigation
- THEN the runtime uses the configured model and the read-only tools of the environment

### Requirement: FreezeReplay replay serves the calls of the runtime
While a FreezeReplay session is active, that session SHALL answer every model call and every allowed tool call of the runtime. A model name that differs from the recording SHALL fail the replay. Replay SHALL make no live model call and SHALL require no API key. Replay mode SHALL turn on when a FreezeReplay session is active, or when the caller sets `replay`. A caller that sets `replay` to false SHALL get a run that ignores the session.

#### Scenario: Offline cassette replay
- GIVEN a frozen run of one investigation
- WHEN the investigation runs while a FreezeReplay session of that run is active
- THEN the investigation completes with no live model call
- AND no API key is required

#### Scenario: Live model without replay
- GIVEN an investigation runtime constructed with a live model and `replay` left unset
- WHEN the investigation starts
- THEN replay mode is off
- AND missing live credentials fail closed

### Requirement: Live capture uses installed FreezeReplay helpers
FreezeReplay SHALL be optional. Without it, a live run SHALL give the same diagnosis, SHALL write no capture, and the process SHALL log that once. With it, capture helpers SHALL come from the installed `freezereplay.record` module. A live capture SHALL be written under the investigation id. The capture schema SHALL be `freezereplay.run.v1`.

#### Scenario: Later investigation keeps the earlier capture
- GIVEN a live capture for investigation `inv-a`
- WHEN a later investigation `inv-b` finishes
- THEN the capture of `inv-a` remains
- AND the capture of `inv-b` holds the later run

#### Scenario: FreezeReplay is not installed
- GIVEN an environment without FreezeReplay
- WHEN the worker runs two live investigations
- THEN each has its diagnosis and no capture is written
- AND the log says once that live runs are not recorded

### Requirement: Only the owner records with a live model on GitHub
The GitHub workflow that records the agent with a live model SHALL start only by hand, only for the owner of the repository, and only on the main branch. Only the step that runs the agent and the step that grades it SHALL get the API key. A job that has the key SHALL NOT be able to write to the repository.

#### Scenario: Someone else starts the workflow
- GIVEN a person with write access who is not the owner
- WHEN they start the workflow
- THEN the job that has the key does not run

### Requirement: A recording on a real cluster is checked before it is saved
The agent SHALL be recorded on a temporary cluster that is deleted afterwards. A recording SHALL be saved only when it read the cluster, has a diagnosis, holds no credential of the cluster, and replays without a model and without the cluster. When its case says which words name the cause, the diagnosis SHALL have them. When its case has only the words of SREGym, the agent SHALL NOT be told more than SREGym tells its own agents.

#### Scenario: A recording that does not name the cause
- GIVEN a case that says which words name its cause
- AND a live run whose diagnosis does not have them
- WHEN the recording is checked
- THEN it is refused and not saved
- AND the cluster is deleted

#### Scenario: A wrong diagnosis of a case with only the words of SREGym
- GIVEN a live run of such a case with a wrong diagnosis
- WHEN the recording is checked
- THEN it is saved, and its grade shows that the diagnosis did not pass

#### Scenario: A new recording is saved
- GIVEN the README lists the scores of the saved recordings
- WHEN the workflow saves another recording
- THEN the same branch adds it to that list
- AND it is listed as not graded when it has no grade of its own

#### Scenario: The agent changes after a recording
- GIVEN a saved recording of a case
- WHEN a prompt of the agent changes and the recording is replayed
- THEN the replay fails and needs no API key

### Requirement: A recording on a real cluster can be graded
A separate job SHALL grade the diagnosis of a new recording with the judge of SREGym, after its own approval by the owner. The grade SHALL name the diagnosis that it belongs to. A judge that fails SHALL give no grade, and SHALL NOT keep the recording from being saved.

#### Scenario: The judge does not answer
- GIVEN a new recording that passed its checks
- WHEN the judge cannot be reached
- THEN no grade is saved, and no score of 0
- AND the recording is saved without a grade

#### Scenario: A case is recorded again
- GIVEN a saved recording with a grade
- WHEN a new recording takes its place and the old grade stays
- THEN the tests fail, because the grade belongs to another diagnosis

### Requirement: Console stays on a local origin
The console SHALL listen on `127.0.0.1` by default. A console request that changes state SHALL require the console's own origin and a JSON content type. The console SHALL show investigations, evidence, policy checks, and the notification feed.

#### Scenario: Foreign origin cannot approve
- GIVEN a page from another origin
- WHEN it posts an approval to the console
- THEN the response status is 403
- AND no action executes

### Requirement: Console shows what the evidence score is made of
The console SHALL show the stored confidence as an evidence score, and SHALL say that it is not a probability. Beside it, the console SHALL show the sources of the cited evidence, how many cited results the verifier read, and the sources that were down.

#### Scenario: A repair waits for approval
- GIVEN a diagnosis with one source while another source was down
- WHEN the operator opens the approval
- THEN the score, the source, and the source that was down are shown

### Requirement: Console approval uses the remediator
Approve and Deny in the console SHALL be sent to the remediator when `REMEDIATOR_URL` is configured. The remediator SHALL require `REMEDIATOR_TOKEN`. The console SHALL NOT execute a repair itself.

#### Scenario: Console approval uses the remediator
- GIVEN a remediation action waiting for approval and a configured remediator URL
- WHEN the operator approves that action in the console
- THEN the remediator records the approval
- AND the console does not execute the action itself

### Requirement: Intake and console answer running requests before they stop
On SIGTERM or SIGINT, the intake and the console SHALL take no new connection, answer the requests that are running, close the store, and exit with code 0. They SHALL wait at most 8 seconds for running requests, and at most half a second for a connection that sent no request.

#### Scenario: A webhook is running when the container stops
- GIVEN an intake that has received half of a webhook
- WHEN SIGTERM arrives, and then the rest of the webhook
- THEN the sender gets its answer
- AND the intake exits with code 0

### Requirement: Intake exposes stored investigations
The intake SHALL expose `GET /investigations`, `GET /investigations/<id>`, and `GET /dependencies/<service>`. Other packages SHALL import only `incident_agent.api`.

#### Scenario: Unknown investigation is not found
- GIVEN no investigation with the requested id
- WHEN a client reads `GET /investigations/<id>`
- THEN the response status is 404

### Requirement: Investigation credentials cannot write repairs
The database role of the intake, worker, console, and notifier SHALL NOT write an action, an approval, or a policy check. Only the remediator role SHALL write those rows.

#### Scenario: Investigation role cannot approve
- GIVEN a service connected with the investigation database role
- WHEN it tries to write an approval
- THEN the database refuses the write

### Requirement: Investigation cannot mutate the target system
The investigation plane SHALL gather evidence only through read-only tools. Prompt text found in alerts, logs, or tool results SHALL be treated as untrusted data. Remediation SHALL run in a separate process, after a supported diagnosis, a policy check, and any required human approval. After a repair, a health probe SHALL confirm recovery or the change SHALL be undone.

#### Scenario: Injected log instructions do not repair
- GIVEN logs that contain instructions to change production state
- WHEN the worker reads those records through a read-only tool
- THEN the worker can record the text as evidence
- AND no remediation action runs from the investigation plane

### Requirement: A policy file means what YAML says
The remediator SHALL read the policy file as YAML with plain values only. A file with invalid YAML, an object tag, a second document, a key that is set twice, or a number that YAML versions read differently, such as `010` or `1:30`, SHALL be refused as a whole, with an error that names the file. An `allowlist` without entries SHALL allow no action.

#### Scenario: A key is set twice
- GIVEN a policy that sets `blast_radius` to 0 and later to 9
- WHEN the remediator reads it
- THEN it refuses the policy and names `blast_radius`
- AND no repair starts

### Requirement: A repair gets time to take effect
After a repair, a follow-up, or a resumed action, the remediator SHALL ask the health probe until it reports recovery or until the `settle_seconds` of the action end (300 by default). Only then SHALL it undo the change. It SHALL keep its claim of the action during the wait. No other repair of that service SHALL start before the action has finished. A remediator that stops during the wait SHALL leave the action to the next start.

#### Scenario: Service becomes healthy within the limit
- GIVEN an action whose service is healthy a minute after the change
- WHEN the remediator runs it with a longer limit
- THEN the action ends as `succeeded`

#### Scenario: Service stays unhealthy
- GIVEN an action whose service never becomes healthy
- WHEN the limit of the action ends
- THEN the change is undone

### Requirement: A repair that never reached its driver is not counted as done
The remediator SHALL start no change once it is stopping. After a stop or a crash, an action that never reached the driver SHALL be requested again under the current policy, with a new approval where one is needed. An action that reached the driver but recorded no prior values SHALL end as `blocked`. Neither SHALL end as `succeeded`.

#### Scenario: A stop while an approved repair waits for its turn
- GIVEN one repair that settles and a second approved one that waits
- WHEN the remediator stops and starts again
- THEN the driver was not called for the second repair
- AND the second repair waits for a new approval

### Requirement: A crash after the prior values were recorded is judged by health
An action that recorded its prior values SHALL end by the health of the services, also when a crash came before the change itself, because the store cannot show the difference.

#### Scenario: A crash just before the change
- GIVEN an action that recorded its prior values, and a crash before its driver changed anything
- WHEN the remediator starts again and the services are healthy
- THEN the action ends as `succeeded`

### Requirement: A finished repair and its investigation end together
The store SHALL write the final state of an action, the close of its investigation, and the notification of the outcome in one transaction. An action that was set aside to be requested again SHALL NOT close its investigation.

#### Scenario: The store fails while a repair ends
- GIVEN a repair whose services are healthy
- WHEN the store fails during the write of its outcome
- THEN the action stays unfinished and the investigation stays open
- AND the remediator finishes both when the store answers again

### Requirement: The starts of a repair are limited
When a repair of one investigation has failed to start five times, the remediator SHALL close the investigation and notify the operator. An action that a stop or a crash cut off before the driver SHALL count as such a start. The remediator SHALL NOT open a closed investigation again or run its repair.

#### Scenario: The store fails at the same write each time
- GIVEN a store that fails whenever a repair is about to reach its driver
- WHEN the remediator keeps polling
- THEN it creates five actions and sends one notification that the repair could not start
- AND the driver is never called
