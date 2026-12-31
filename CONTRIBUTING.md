# Contribute

Open an issue before a large change, so that its scope is agreed first. Report a weakness [privately](SECURITY.md).

## Set up

Python 3.12 or newer is needed.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-lint.txt "pytest>=8.4.2"
```

## Run the checks

```bash
python -m pytest -q
python -m tests.mutation
ruff check .
mypy
```

`tests.mutation` removes one safety control at a time and requires a test to fail. `mypy` checks the package and not the tests, with the settings in `pyproject.toml`.

The tests of the Postgres store are skipped without a database. To run them, start a server for the tests alone, because they create and delete databases and roles in it:

```bash
docker run --rm --detach --name incident-agent-tests --publish 127.0.0.1:55432:5432 --env POSTGRES_HOST_AUTH_METHOD=trust postgres:16
TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/postgres python -m pytest -q
docker stop incident-agent-tests
```

The tests of recording and replay are skipped without FreezeReplay. To run them, install it:

```bash
python -m pip install -r requirements-recording.txt
```

To record the agent on a real incident in a temporary Kubernetes cluster, see [tests/sregym](tests/sregym/README.md).

The requirements are in [`openspec/`](openspec/README.md). When you change them, check the files with Node.js:

```bash
npm ci
npm run openspec:validate
```

## What a pull request needs

- One topic, and a text that says what was wrong and what changes for a user.
- A test that fails without your change. A new safety control also needs an entry in `tests/mutation.py`.
- The documentation and `openspec/` in step with the behavior, and a line in [CHANGELOG.md](CHANGELOG.md) when a user notices the change.
- No breaking change of the [public interface](docs/api.md) without a reason in the text. After an addition, run `python -m tests.api.test_public_interface` to record it.
- No credentials, and no names or data of real systems.

Contributions are under the [Apache License 2.0](LICENSE).
