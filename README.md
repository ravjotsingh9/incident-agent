# Incident investigation agent

This agent takes an alert, investigates it with a language model, and stores a diagnosis that cites its evidence. A second model role checks the diagnosis against that evidence. A repair runs only when the policy allows it: the default mode changes nothing, and `human-approval` waits for a person.

The design assumes that the model can be wrong, that a process can stop at any step, and that logs and alerts can contain hostile text. The [design decisions](#design-decisions) follow from this.

![The console asks for approval: the diagnosis, the four cited pieces of evidence, six passed policy checks, and the buttons Approve and Deny](docs/images/approval.png)

*The console during the [quickstart](#quickstart), where a scripted model gives the diagnosis.*

This is an early version, and settings can still change. Automatic repair is experimental: `dry-run` and `human-approval` are the recommended policy modes. The known [limits](#limits) are listed below.

## Benchmark scores

The agent investigates faults that [SREGym](https://github.com/SREGym/SREGym) puts into applications on a real Kubernetes cluster, with a live model. The judge of SREGym, a separate model call, then compares each diagnosis with the known cause.

<!-- scores: written by python -m tests.sregym.scores -->

**3 of 5 graded diagnoses passed.** 5 of 17 problems are recorded so far.

| Fault to find | Application | Score (0 to 1) | Result |
| --- | --- | --- | --- |
| [The quota that rejects search pods without a memory setting](tests/sregym/frozen/sregym-memory-quota.json) | Hotel reservation | [1.00](tests/sregym/grades/sregym-memory-quota.json) | Passed |
| [The sidecar that keeps the jobs from completing](tests/sregym/frozen/sregym-stuck-jobs.json) | Hotel reservation | [1.00](tests/sregym/grades/sregym-stuck-jobs.json) | Passed |
| [The network policy that cuts one service off](tests/sregym/frozen/sregym-blocked-network.json) | Hotel reservation | [1.00](tests/sregym/grades/sregym-blocked-network.json) | Passed |
| [The admission webhook that rewrites the memory limits of new pods](tests/sregym/frozen/sregym-webhook-memory-limits.json) | Social network | [0.11](tests/sregym/grades/sregym-webhook-memory-limits.json) | Did not pass |
| [The update that stops every old pod before a new one is ready](tests/sregym/frozen/sregym-update-stops-all-pods.json) | Social network | [0.56](tests/sregym/grades/sregym-update-stops-all-pods.json) | Did not pass |

<!-- /scores -->

Each score is for one run, the latest that was saved, and the judge uses the same model as the agent. For three problems, a diagnosis that does not name the cause is refused and never gets a score. [How the runs are recorded and graded](tests/sregym/README.md#grades) has the details.

## Quickstart

See one incident from the alert to an approved repair. You need Python 3.12 or newer, and no model key, database, or cluster:

```bash
git clone https://github.com/ravjotsingh9/incident-agent.git
cd incident-agent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m examples.quickstart
```

It prints the address of the console, where you read the evidence and approve the repair. The system is a small made-up bookshop, and **a scripted model answers, which knows the fault in advance**. So this shows how the agent works, and not how good its diagnoses are:

> commit 9d4e77c lowered the database connections of orders from 20 to 2. Orders now waits for a free connection, and web fails with it (ev-6, ev-13, ev-7, ev-9).

One setting puts [a real model](examples/quickstart/README.md#use-a-real-model) in its place.

## How it works

```mermaid
flowchart LR
    alerts([Alertmanager]) --> intake[Intake]
    intake --> db[(Postgres<br/>queue, evidence, audit)]

    subgraph read [Read-only access]
        worker[Worker]
    end
    subgraph write [Write access]
        remediator[Remediator<br/>policy, approval, rollback]
    end

    db <--> worker
    worker <--> model([Model provider])
    worker -- read-only tools --> telemetry([Telemetry and Kubernetes])
    db <--> remediator
    remediator -- your driver --> system([Your system])
    db --> console[Console]
    person([Operator]) --> console
    console -- approve or deny --> remediator
    db --> notifier[Notifier] --> slack([Slack or a file])
```

1. **Intake** stores the alert before it answers, and joins related alerts into one investigation.
2. **The worker** collects the usual evidence without asking a model. Then several theories are tested in parallel, and a lead model writes a diagnosis that must cite stored evidence.
3. **The verifier**, a second model role, must open every cited result, except those whose source was down. It can support the diagnosis, contradict it, or leave it unresolved.
4. **The remediator** maps a supported diagnosis to a repair that you defined, and checks the policy. It waits for approval, applies the change, and watches the health of your services. If they do not recover, it undoes the change.

## Design decisions

| Decision | Why | What it costs |
| --- | --- | --- |
| **The model has no tool that writes.** The registry refuses any tool whose effect is not `read`, and a repair is not a tool ([registry.py](incident_agent/tools/registry.py)) | Logs and alerts are untrusted text, so what the model can call is limited to reading | The agent can only do repairs that you defined in advance |
| **Investigation and repair are separate processes with separate database roles** ([migrate.py](incident_agent/storage/migrate.py)) | The database refuses an action or an approval from the worker, also when the worker has a bug | One more service to run |
| **The policy is checked in code.** The evidence score is computed from recorded facts, and a repair must pass every check of the policy ([diagnosis.py](incident_agent/investigation/diagnosis.py)) | The confidence that a model states is not evidence | The score counts evidence. It is not a probability |
| **The old values are stored before anything changes** ([remediation.py](incident_agent/remediation/remediation.py)) | When a process stops during a repair, the next start can check the result and undo the change | A driver must be able to say what it will change |
| **Postgres is the queue.** Workers claim with `SKIP LOCKED` and hold a lease, and a worker that lost its lease can no longer write ([postgres_store.py](incident_agent/storage/postgres_store.py)) | One system to run and back up. The result, the closed investigation, and the notification of a repair fit in one transaction | The throughput is lower than that of a dedicated message queue |
| **Your system is data.** The agent knows no service of its own, and extensions import only `incident_agent.api` ([system.py](incident_agent/shared/system.py)) | The core can change without breaking your package. A test records the public interface | You describe your services before a repair is possible |

## How it is tested

- **Safety controls are removed, one at a time, and a test must fail.** `python -m tests.mutation` does this for a list of controls, such as the allowlist, the verifier, and the rollback.
- **One contract runs against both stores.** The same tests cover the memory store and real Postgres.
- **A recorded investigation is replayed** without a model, with [FreezeReplay](https://github.com/ravjotsingh9/FreezeReplay). The replay fails when its model calls, tool results, or diagnosis change.
- **Runs on a real cluster can be recorded too.** A [pipeline](tests/sregym/README.md) lets [SREGym](https://github.com/SREGym/SREGym) break an application on Kubernetes, records the agent with a live model, and saves the frozen run for the tests.
- **The documents are tested.** Settings, defaults, links, and code examples are checked against the code.

```bash
python -m pip install -r requirements.txt "pytest>=8.4.2"
python -m pytest -q
python -m tests.mutation
```

[CONTRIBUTING.md](CONTRIBUTING.md) has the setup with Postgres, and the linter and type checks. The requirements are in [`openspec/`](openspec/README.md).

## Limits

- **The quality of the diagnoses is measured only roughly.** The [scores](#benchmark-scores) are for one run of each recorded problem, and do not say how often a live model finds the right cause.
- **The console and the alert intake have no login.** They listen on `127.0.0.1`. Put a proxy with a login in front before you open them to a network.
- **Logs go to the model provider as they are.** [docs/security.md](docs/security.md) says what is hidden and what is not.
- **One installation repairs one Kubernetes namespace.**
- **Without a description of your system, nothing is repaired.** The agent then has only the text of an alert and the answers of the [telemetry addresses](docs/tools.md#settings), and it needs a real model.

## Documents

| Read this | To |
| --- | --- |
| [docs/operate.md](docs/operate.md) | Install it, run the services, and find every setting and the repair policy |
| [docs/api.md](docs/api.md) | Describe your system, write its repairs, and add a console panel |
| [docs/tools.md](docs/tools.md) | See every investigation tool, and add one |
| [docs/security.md](docs/security.md) | Know what data goes where |
| [SECURITY.md](SECURITY.md) | Report a weakness, and read the security model |
| [CHANGELOG.md](CHANGELOG.md) | See what changed in each version |

## License

Copyright 2026 Ravjot Singh. [Apache License 2.0](LICENSE).
