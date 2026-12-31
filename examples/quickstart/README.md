# Quickstart

One incident from the alert to the repair, on your machine. Run it from the root of the repository, after the install in the [README](../../README.md#quickstart):

```bash
python -m examples.quickstart
```

1. The bookshop has a fault: `orders` may open only 2 database connections, so `web` fails too.
2. An alert about `web` goes to the intake, as from Alertmanager.
3. The agent reads metrics, logs, changes, and commits over HTTP. The lead writes a diagnosis, and the verifier reads the evidence it cites.
4. A repair waits in the console, with the evidence and the policy checks. Approve it.
5. The driver changes the setting, the probe sees healthy services, and the investigation closes.

**The model is scripted.** It knows the answer in advance and takes the turns that a real one takes. A good diagnosis here says nothing about quality. The tools, the evidence, the verifier's rule, the policy, the approval, and the repair are the real code.

Everything runs in one process, on free ports of `127.0.0.1`, and in memory. Settings of your shell, such as the address of a trace collector, are ignored. Ctrl-C ends it. The link "Open trace" leads nowhere, because no trace viewer runs.

## Use a real model

Give the key of your provider and turn the model on:

```bash
export OPENAI_API_KEY=your-key
LIVE_INVESTIGATION=1 python -m examples.quickstart
```

For another provider, set `LLM_PROVIDER` to `anthropic`, `xai`, or `gemini`, and its own key. The [settings](../../docs/operate.md#settings) name them all. The settings of the provider, `LLM_…`, `INVESTIGATION_…`, and your proxy are the only ones that apply here. A wrong number in them ends the start with one line that names the setting. This costs a few model requests, at most 30. The provider gets the data of the bookshop and nothing else. A real model may find another cause or none, and then no repair is offered. With FreezeReplay installed, the run is also written to `capture/`.

## Use your own system

| File | What you write in its place |
| --- | --- |
| `bookshop.py` | A [`System`](../../docs/api.md#describe-your-system), a [driver and a probe](../../docs/api.md#repair-your-system), and [your telemetry](../../docs/tools.md#telemetry-over-http) |
| `remediation.policy.yaml` | Your [policy](../../docs/operate.md#policy). Start with `mode: dry-run` |
| `scripted_model.py` | No replacement is needed. A real model takes its place |
| `__main__.py` | No replacement is needed. A real installation [runs each service](../../docs/operate.md#run) as its own process and shares a Postgres database |
