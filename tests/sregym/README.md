# The agent on SREGym

Two separate pipelines run the agent on real incidents. Each one starts only by hand, and neither starts the other:

- **[Record](#record-on-github)** makes one incident, saves the run for the tests, and grades its diagnosis.
- **[Benchmark](#benchmark)** runs the 17 problems of SREGym Lite, and writes [the page that shows where the agent stands](../../benchmarks/sregym-lite/README.md). It saves no recording.

## Recordings

The first pipeline records the agent on a real incident. [SREGym](https://github.com/SREGym/SREGym) (MIT license) creates a temporary Kubernetes cluster and puts a fault into its hotel reservation application. The agent investigates it with a live model, [FreezeReplay](https://github.com/ravjotsingh9/FreezeReplay) freezes the run, and the frozen run is saved in `frozen/`. From then on, the tests replay it without a model, a key, or a cluster, and fail when the agent does something else.

It follows the HolmesGPT example of FreezeReplay, with this agent in place of HolmesGPT.

| Case | Alert | Cause | SREGym problem |
| --- | --- | --- | --- |
| `sregym-memory-quota` | A deployment has no available pods | A quota rejects pods that do not declare their memory | `namespace_memory_limit` |
| `sregym-wrong-pods` | Requests to a service fail | The service also selects the pods of another deployment | `service_wrong_pod_selection_hotel_reservation` |
| `sregym-stuck-jobs` | Jobs do not complete | A sidecar in each job never exits | `cronjob_sidecar_blocks_completion_hotel_reservation` |

A case has a recording when `frozen/` has a file for it. Only the investigation is recorded, not a repair. The agent uses its `kubernetes` tools. The telemetry servers of SREGym are not connected, so its metrics and logs tools answer as sources that are down.

## Record on GitHub

The workflow [`record-sregym.yml`](../../.github/workflows/record-sregym.yml) uses live Gemini. It starts only by hand, only for the owner of the repository, and only on `main`. The key is a secret of an environment, so each run also waits for the approval of the owner.

One-time setup, in the settings of the repository:

1. Under **Environments**, create `sregym-recording`.
2. Turn on **Required reviewers**, and add only the owner. Leave **Prevent self-review** off.
3. Under **Deployment branches and tags**, choose **Selected branches and tags**, and add `main`.
4. Add the environment secret `GEMINI_API_KEY`. Do not add it as a repository secret, which any workflow could read.
5. Under **Actions**, **General**, turn on **Allow GitHub Actions to create and approve pull requests**. Without it, a run still pushes its branch, and its summary links to the page where you open the pull request yourself.

Do this before the first run. GitHub creates a missing environment by itself, without any protection.

To record:

1. Under **Actions**, open **Record the agent on SREGym**, choose a case, run it on `main`, and approve the run.
2. The first job makes the incident, runs the agent, freezes and checks the run, deletes the cluster, and replays the recording without the key.
3. The second job [grades](#grades) the diagnosis. It uses the key too, so it waits for a second approval. Give it within three days, because GitHub then deletes the recording that the jobs share. To go on without a grade, reject it.
4. The last job opens a pull request with the recording and its grade. It does so without a grade when the second job fails.
5. Approve the checks of that pull request, which GitHub holds back when a workflow opened it. Read the recording before you merge.

The key may send 10 requests in a minute. The agent and its verifier share one limit of 9, and the judge starts when the last request of the agent is more than a minute old. If your key allows more, raise `LLM_REQUESTS_PER_MINUTE` in the workflow.

In a public repository, the log, the stored artifact, and the branch are public before you review them. They hold names, addresses, and logs of the temporary cluster. `check_recording.py` stops the job when the recording holds a credential of the cluster or a private path, has no data from the cluster, ends with a failed model call, or has a diagnosis that does not name the cause. It finds the usual words and not their meaning, so read the diagnosis too.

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

To grade a recording in `frozen/` on your computer, you need Git, uv, and a key, but no cluster:

```bash
python -m tests.sregym.grade sregym-memory-quota
```

## Benchmark

SREGym Lite is a set of 17 problems in three applications, and SREGym has a public leaderboard for it. The workflow [`benchmark-sregym.yml`](../../.github/workflows/benchmark-sregym.yml) shows where this agent stands. It uses the environment `sregym-recording`, so it has the same setup and the same protection.

1. Under **Actions**, open **Benchmark the agent on SREGym Lite**, run it on `main`, and approve the run once for all problems.
2. The problems run one after another, each in a new cluster. The agent diagnoses the fault, and the judge of SREGym grades the diagnosis. All 17 take about three to four hours, because they share a key that may send [10 requests in a minute](#record-on-github).
3. The last job writes [the page](../../benchmarks/sregym-lite/README.md), and opens a pull request with it.

A problem without a result, for example because Gemini did not answer, is shown as that and does not count as a miss. After five hours, no new problem starts, because GitHub ends a job after six.

A recording and a benchmark never run at the same time. The later one waits until the other is done, also while that one waits for an approval.

The agent gets what SREGym tells every agent, and never the name of the problem. `leaderboard.json` holds the scores of the other agents and the day they were read. To run one problem on your computer, you need what a recording needs, and a machine with 8 processors and 16 GB of memory for the larger applications, as SREGym advises:

```bash
python -m tests.sregym.benchmark start namespace_memory_limit
python -m tests.sregym.benchmark diagnose namespace_memory_limit
python -m tests.sregym.benchmark grade namespace_memory_limit
python -m tests.sregym.cluster delete
```

## When a replay fails

A changed prompt, tool, limit, or default model of the agent changes its requests, and then the recording no longer matches. If you did not mean to change that, undo it. Otherwise record the case again. Its old grade then no longer belongs to it, so grade it again or delete the grade.

## Tests

`python -m pytest -q tests/sregym` replays every recording, and runs the pipeline with stand-ins for the model and the cluster. `python -m pytest -q tests/sregym/on_cluster.py` uses a real cluster and a stand-in for the model. `python -m pytest -q tests/sregym/with_judge.py` uses the judge of SREGym and a stand-in for its model. Neither needs a key, and CI runs both for pull requests that change the investigation, its tools, or this folder.

## Add a case

1. Describe it in `cases.py`. The alert gives only what an engineer on call would see.
2. Add its config to `agents/`, and its name to the choices in `record-sregym.yml`.
3. Add its words and a right diagnosis to `test_sregym_pipeline.py`.
4. Look in the cluster for names that give the fault away.
