# Data handling

What the agent reads, where it goes, and what is hidden. Read this before you connect a real system.

**In short:** with a real model, alert text, logs, events, and object definitions go to your model provider. Logs are not cleaned. If they can hold credentials or personal data, the provider gets them too.

## What is read

- **Alerts:** everything that a sender posts to the alert intake.
- **Telemetry, commits, and objects:** the answers of the [tools](tools.md) that your environment names. A tool only reads. For a cluster, that is everything that the `kubectl` access of the worker allows, so give it a role that cannot read more than it needs. [One tool](tools.md) also opens a connection to a cache and sends it a `PING`.

## What goes where

| Place | What it gets | When |
| --- | --- | --- |
| Model provider | The labels and annotations of the first alert (up to 2,000 characters), or your own text for an alert that your `System` knows. The names of the other alerts, the texts of your `System` and environment, and the results of the tools. A result goes in pages of 4,000 characters, and the model can ask for more pages | `LIVE_INVESTIGATION=1`. The address is that of `LLM_PROVIDER`, or your `*_BASE_URL` |
| Your telemetry servers | The queries that the model writes | A tool runs |
| Postgres | Alerts as they came, every tool result with its arguments, diagnoses, actions, notifications, and the audit log. Logs, events, tables, and descriptions of a cluster are cut at 40,000 characters | Always, with `DATABASE_URL`. Otherwise in memory, and in the file `STORE_PATH` if set |
| Trace collector | Every message to and from the model, and every tool result | `JAEGER_OTLP_ENDPOINT` is set |
| Files in `CAPTURE_DIR` | The same as the traces. FreezeReplay replaces email addresses and credentials that it knows, but not all | FreezeReplay is installed and the model is real |
| `NOTIFICATION_STREAM` file | The text of the first assessment, the status, the diagnosis, and the reason of each investigation, and its actions. Also evidence handles, tokens, and cost | The notifier runs |
| Slack | The same as text, without tokens and cost. The text of a diagnosis can name evidence handles | `SLACK_WEBHOOK_URL` is set |
| Logs of the services | Errors with their details. A detail can quote an address or an answer of another service | Always |

No data is deleted automatically in any of these places. To limit how long data stays, delete it in your database, collector, and files.

## What is hidden

**Hiding by name is best effort. It does not replace a Secret.** It catches the usual ways to write a credential in the open, and misses others.

The Kubernetes tools replace these values before the model, the database, or a trace gets them:

- Every value of a Secret, and every binary value of a ConfigMap.
- The whole `value` of an `env` entry, and of any other entry with a `name`, when the name looks like a credential.
- The value of a ConfigMap key whose name looks like a credential.
- In the text of a ConfigMap, everything after a name such as in `DB_PASSWORD=…`, `password: …`, or `"apiKey": "…"`, up to the end of the line. Later lines go too when they look like a part of the value: deeper lines, an open quote or bracket, or a `\` at the end. This often hides harmless text beside the credential.
- The annotation `last-applied-configuration`, which is left out.

A name looks like a credential when it contains `pass`, `pwd`, `secret`, `token`, `credential`, `authorization`, `cookie`, or a key such as `api_key`, `access-key`, or `privateKey`. Upper and lower case are the same. This also hides harmless values, such as `MAX_TOKENS`. It does not match other names, such as `SSH_KEY`, `TLS_KEY`, `CLIENT_KEY`, `KEY`, `JWT`, `PSK`, `DB_PW`, or `creds`.

`describe_resource` shows the output of `kubectl describe` only for common kinds whose form is known. For every other kind, such as a Secret, a ConfigMap, or a custom resource, it shows the object as `get_resource` does, with its events.

A hidden value is shown as its length and a fingerprint. Equal values have equal fingerprints in one run, so the model can see that a password changed or does not match. The key of the fingerprint is new for each run and is stored nowhere. Whoever can write guesses into the cluster under such a name can compare their fingerprints within one run.

For the other tools, the value of a setting whose name contains KEY, TOKEN, SECRET, or PASSWORD is removed from their results when it has 8 characters or more. This covers only the settings that a toolset declares.

## What is not hidden

- **Logs and events.** They are not cleaned at all. The same goes for metrics, exceptions, commits, traces, and alerts.
- A credential under a name that does not look like one, such as the password inside `DATABASE_URL=postgres://user:password@host`.
- Arguments of a command, such as `--password=…`, other annotations, labels, and other fields of an object, also when their own name is `password`.
- A value that changes while `describe_resource` works: it reads the object, then its description.
- In the text of a ConfigMap, a name without `=` or `:` right after it, such as `requirepass …` of Redis, `<password>…</password>`, `password[0]=…`, or `name: DB_PASSWORD` with its `value` on the next line.
- The tables of `list_resources`, where a custom resource chooses its own columns.

Put credentials into Secrets and refer to them. Then no definition holds them.

## Who can read it

The alert intake and the console have no login. Who reaches one of them can read the stored investigations with their evidence, and in the console also approve a repair. Both listen on `127.0.0.1` by default. Put a proxy with a login in front before you open them to a network. Only the remediator asks for a token, which it shares with the console.
