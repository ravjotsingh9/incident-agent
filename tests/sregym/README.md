# Recordings on SREGym

This pipeline records the agent on a real incident. [SREGym](https://github.com/SREGym/SREGym) (MIT license) creates a temporary Kubernetes cluster and puts a fault into an application that runs there. The agent investigates it with a live model, [FreezeReplay](https://github.com/ravjotsingh9/FreezeReplay) freezes the run, and the frozen run is saved in `frozen/`. From then on, the tests replay it without a model, a key, or a cluster, and fail when the agent does something else.

It follows the HolmesGPT example of FreezeReplay, with this agent in place of HolmesGPT.

| Case | Alert | Cause | SREGym problem |
| --- | --- | --- | --- |
| `sregym-memory-quota` | A deployment has no available pods | A quota rejects pods that do not declare their memory | `namespace_memory_limit` |
| `sregym-wrong-pods` | Requests to a service fail | The service also selects the pods of another deployment | `service_wrong_pod_selection_hotel_reservation` |
| `sregym-stuck-jobs` | Jobs do not complete | A sidecar in each job never exits | `cronjob_sidecar_blocks_completion_hotel_reservation` |

The other cases have no alert of their own. The agent gets the words that SREGym gives to its own agents: the application, its namespace, what it does, and that something is wrong. They are the same for every problem of an application.

| Case | Application | Cause | SREGym problem |
| --- | --- | --- | --- |
| `sregym-slow-request-filter` | Online shop | The slow pattern in a request filter that uses all the CPU of the edge proxy | `edge_request_filter_cpu_saturation` |
| `sregym-blocked-network` | Hotel reservation | The network policy that cuts one service off | `network_policy_block` |
| `sregym-variable-set-twice` | Online shop | The variable that is set twice, so that the wrong value wins | `env_variable_shadowing_astronomy_shop` |
| `sregym-webhook-memory-limits` | Social network | The admission webhook that rewrites the memory limits of new pods | `mutating_webhook_resource_limits_social_network` |
| `sregym-stuck-deletion` | Hotel reservation | The controller that lost the permission to finish a deletion | `finalizer_deadlock_controller_hotel_reservation` |
| `sregym-unreadable-message` | Online shop | The unreadable message that blocks a queue | `kafka_poison_pill_hol_block` |
| `sregym-node-local-service` | Online shop | The service that answers only callers on its own node | `internal_traffic_policy_local_astronomy_shop` |
| `sregym-dns-denies-service` | Social network | The DNS of the cluster, which denies that one service exists | `service_dns_resolution_failure_social_network` |
| `sregym-cache-password` | Online shop | The cache that asks for a password that its clients do not have | `valkey_auth_disruption` |
| `sregym-old-password` | Online shop | The service that still uses a password from before it was changed | `secret_rotation_stale_env_credentials_astronomy_shop` |
| `sregym-wrong-port-and-node` | Online shop | A wrong port, and a node that does not exist | `unschedulable_incorrect_port_assignment` |
| `sregym-shared-disk` | Social network | The disk that replicas on different nodes all need | `duplicate_pvc_mounts_social_network` |
| `sregym-update-stops-all-pods` | Social network | The update that stops every old pod before a new one is ready | `rolling_update_misconfigured_social_network` |
| `sregym-retry-overload` | Hotel reservation | The retries that keep a service overloaded after a short burst | `search_rate_retry_collapse_hotel_reservation` |

Together they are the problems of SREGym Lite. For these other cases, SREGym installs its standard set of tools (`full`), and for the first three a smaller one (`svelte`).

A case has a recording when `frozen/` has a file for it. Only the investigation is recorded, not a repair. The agent uses its `kubernetes` tools. The telemetry servers of SREGym are not connected, so its metrics and logs tools answer as sources that are down.

## Record on GitHub

The workflow [`record-sregym.yml`](../../.github/workflows/record-sregym.yml) uses live Gemini. It starts only by hand, only for the owner of the repository, and only on `main`. The key is a secret of an environment, so each run also waits for the approval of the owner.

One-time setup, in the settings of the repository:

1. Under **Environments**, create `sregym-recording`.
2. Turn on **Required reviewers**, and add only the owner. Leave **Prevent self-review** off.
3. Under **Deployment branches and tags**, choose **Selected branches and tags**, and add `main`.
4. Add the environment secret `GEMINI_API_KEY`. Do not add it as a repository secret, which any workflow could read.

Do this before the first run. GitHub creates a missing environment by itself, without any protection.

To record:

1. Under **Actions**, open **Record the agent on SREGym**, choose a case, run it on `main`, and approve the run.
2. The first job makes the incident, runs the agent, freezes and checks the run, deletes the cluster, and replays the recording without the key.
3. The second job [grades](#grades) the diagnosis. It uses the key too, so it waits for a second approval. Give it within three days, because GitHub then deletes the recording that the jobs share. To go on without a grade, reject it.
4. Two more jobs follow, without the key. One writes the score into the [README of the repository](../../README.md#benchmark-scores). The last one pushes the recording, its grade, and that README to a new branch, and links to it in the summary. It does so without a grade when the second job fails.
5. Read the recording, and open a pull request.

The key may send 10 requests in a minute. The agent and its verifier share one limit of 9, and the judge starts when the last request of the agent is more than a minute old. If your key allows more, raise `LLM_REQUESTS_PER_MINUTE` in the workflow.

In a public repository, the log, the stored artifact, and the branch are public before you review them. They hold names, addresses, and logs of the temporary cluster. `check_recording.py` stops the job when the recording holds a credential of the cluster or a private path, has no data from the cluster, ends with a failed model call, or has no diagnosis. For the first three cases, it also stops the job when the diagnosis does not name the cause. It finds the usual words and not their meaning, so read the diagnosis too. For the other cases, a wrong diagnosis is saved with its grade, and you decide whether to merge it. When it refuses a recording that holds nothing private, the log shows the last two replies of the model.

## Record on your computer

You need Docker, [kind](https://kind.sigs.k8s.io/), `kubectl`, Git, [uv](https://docs.astral.sh/uv/), and Helm 4. On Linux, SREGym also needs [more inotify limits](https://github.com/SREGym/SREGym/blob/main/kind/README.md#linux-and-wsl2-host-settings). From the root of the repository:

```bash
python -m pip install -r requirements.txt -r requirements-recording.txt "pytest>=8.4.2"
export GEMINI_API_KEY=your-key
python -m tests.sregym.record sregym-memory-quota
```

This runs every step, deletes the cluster, and writes to `frozen/`. SREGym is downloaded at a fixed commit and never gets the key. The agent uses only the credentials of the temporary cluster, so it cannot read another cluster of yours.

In a recording, FreezeReplay replaces values that look like credentials with placeholders. The agent reads the placeholders during the live run too, so that its replay sees the same text.

## Grades

SREGym has a judge: a separate model call that compares a diagnosis with the known cause, and answers nine questions about the place of the fault, its kind, and its scope. The score is about the share of questions with a yes, and 0.70 passes. The judge, its questions, and the known causes come from SREGym at the same fixed commit. The model is `gemini-3.5-flash-lite`, which the agent uses too, so the two can share a blind spot.

A grade is saved in `grades/`, with the hash of the diagnosis that it belongs to. A low score stops nothing. Read it as a rough measure, because the judge can answer in another way the next time. When the judge fails, there is no grade, and not a score of 0. SREGym also grades repairs, which are not recorded here.

The README of the repository lists the scores of all recordings in `frozen/`. The workflow keeps it in step. After you record, grade, or delete a grade on your computer, or when two recordings conflict in the README, write the list again:

```bash
python -m tests.sregym.scores
```

To grade a recording in `frozen/` on your computer, you need Git, uv, and a key, but no cluster:

```bash
python -m tests.sregym.grade sregym-memory-quota
```

## When a replay fails

A changed prompt, tool, limit, or default model of the agent changes its requests, and then the recording no longer matches. If you did not mean to change that, undo it. Otherwise record the case again. Its old grade then no longer belongs to it, so grade it again or delete the grade.

## Tests

`python -m pytest -q tests/sregym` replays every recording, and runs the pipeline with stand-ins for the model and the cluster. `python -m pytest -q tests/sregym/on_cluster.py` uses a real cluster and a stand-in for the model. It runs `sregym-memory-quota`, or the case in `SREGYM_CASE`. `python -m pytest -q tests/sregym/with_judge.py` uses the judge of SREGym and a stand-in for its model. Neither needs a key, and CI runs both for pull requests that change the investigation, its tools, or this folder.

## Add a case

1. Describe it in `cases.py`. The alert gives only what an engineer on call would see.
2. Add its config to `agents/`, and its name to the choices in `record-sregym.yml`.
3. If it has an alert of its own, add its words and a right diagnosis to `test_sregym_pipeline.py`.
4. Look in the cluster for names that give the fault away.
