"""No Kubernetes tool shows a value whose name looks like a credential."""

from __future__ import annotations

import base64
import json
import re
import subprocess
import time
from typing import Any

import pytest

from incident_agent.tools.kubernetes.private import Hider, can_describe
from incident_agent.tools.base import ToolError
from tests.tools.cluster import cluster_tools

SECRET = "hunter2-hunter2"
FILE = f"level=debug\nDB_PASSWORD={SECRET}\napi:\n  apiKey: \"{SECRET}\"\n{{\"token\": \"{SECRET}\", \"host\": \"db\"}}\n"
ENV = [
    {"name": "DB_PASSWORD", "value": SECRET},
    {"name": "TOKEN_COPY", "value": SECRET},
    {"name": "LEVEL", "value": "debug"},
    {"name": "API_KEY", "valueFrom": {"secretKeyRef": {"name": "login", "key": "api"}}},
    {"name": "EMPTY_PASSWORD", "value": ""},
]
KEY_FILE = "-----BEGIN KEY-----\nabcdefgh\nij==\n-----END KEY-----\n"


def owned(kind: str, name: str, owner: str, **fields: Any) -> dict[str, Any]:
    references = [{"kind": owner, "name": "web", "controller": True}] if owner else []
    versions = {"Pod": "v1", "ConfigMap": "v1", "Deployment": "apps/v1", "ReplicaSet": "apps/v1"}
    metadata = {"name": name, "namespace": "shop", "ownerReferences": references}
    return {"apiVersion": versions.get(kind, "example.com/v1"), "kind": kind, "metadata": metadata, **fields}


def template(env: list[dict[str, Any]], image: str = "web:1") -> dict[str, Any]:
    applied = {"kubectl.kubernetes.io/last-applied-configuration": json.dumps(env)}
    return {"metadata": {"annotations": applied}, "spec": {"containers": [{"name": "app", "image": image, "env": env}]}}


CONFIG = owned("ConfigMap", "settings", "", data={"DB_PASSWORD": SECRET, "tls.private-key": KEY_FILE, "app.conf": FILE, "LEVEL": "debug"})
OLD_ENV = [{"name": "DB_PASSWORD", "value": "old-password-1"}, *ENV[1:]]
OBJECTS = {
    "pod": {**owned("Pod", "web-1", "ReplicaSet"), "spec": template(OLD_ENV)["spec"]},
    "deployment": owned("Deployment", "web", "", spec={"template": template(ENV)}),
    "configmap": CONFIG,
    # A custom resource repeats the form of an `env` entry anywhere.
    "webapp": owned("WebApp", "web", "", spec={"settings": {"env": ENV}}),
}
# The text of `kubectl describe` for these objects, shortened.
DESCRIBED = {
    "pod": f"Name:  web-1\nContainers:\n  app:\n    Environment:\n      DB_PASSWORD:     old-password-1\n      TOKEN_COPY:      {SECRET}\n      LEVEL:           debug\n"
    "      API_KEY:         <set to the key 'api' in secret 'login'>  Optional: false\n    Mounts:\n      /secrets from login (ro)\nVolumes:\n  login:\n    SecretName:  login\n",
    "deployment": f"Name:  web\nPod Template:\n    Environment:\n      DB_PASSWORD:  {SECRET}\n      TOKEN_COPY:   {SECRET}\n      LEVEL:        debug\n",
}


def cluster(arguments: list[str]) -> "subprocess.CompletedProcess[str]":
    kind = arguments[1]
    if arguments[0] == "describe":
        answer = DESCRIBED[kind]
    elif kind == "events":
        answer = "LAST SEEN  TYPE  REASON\n1m  Warning  BackOff\n"
    elif kind in OBJECTS:
        answer = json.dumps(OBJECTS[kind])
    else:
        versions = [
            owned("ReplicaSet", f"web-{number}", "Deployment", spec={"template": template(env, f"web:{number}")})
            for number, env in ((1, OLD_ENV), (2, ENV))
        ]
        for number, item in enumerate(versions):
            item["metadata"]["annotations"] = {"deployment.kubernetes.io/revision": str(number + 1)}
        # The pod differs from the version that owns it.
        pod = owned("Pod", "web-1", "ReplicaSet", spec=template(OLD_ENV)["spec"])
        pod["metadata"]["ownerReferences"][0]["name"] = "web-2"
        answer = json.dumps({"items": [*versions, pod, CONFIG]})
    return subprocess.CompletedProcess(arguments, 0, answer, "")


CALLS = [
    *(("get_resource", {"kind": kind, "name": "web", "namespace": "shop"}) for kind in OBJECTS),
    *(("describe_resource", {"kind": kind, "name": "web", "namespace": "shop"}) for kind in OBJECTS),
    ("check_pods", {"namespace": "shop"}),
    ("list_recent_changes", {"namespace": "shop"}),
]


@pytest.mark.parametrize(("name", "arguments"), CALLS, ids=[f"{name}-{given.get('kind', '')}" for name, given in CALLS])
def test_no_tool_shows_a_literal_credential(name: str, arguments: dict[str, Any]) -> None:
    result = cluster_tools(cluster, lambda *_: "").run({"name": name, "arguments": arguments})
    shown = json.dumps(result)
    assert not [text for text in (SECRET, "old-password-1", "abcdefgh", "ij==") if text in shown], shown
    if name != "list_recent_changes":
        assert "fingerprint" in shown
    if arguments.get("kind"):
        assert "debug" in shown, "other values stay"


def test_equal_values_stay_comparable_in_every_tool() -> None:
    tools = cluster_tools(cluster, lambda *_: "")

    def run(tool: str, /, **arguments: Any) -> Any:
        return tools.run({"name": tool, "arguments": {"namespace": "shop", **arguments}})

    env = run("get_resource", kind="deployment", name="web")["object"]["spec"]["template"]["spec"]["containers"][0]["env"]
    mark = env[0]["value"]["fingerprint"]
    assert env[1]["value"]["fingerprint"] == mark and env[0]["value"]["length"] == len(SECRET)
    # An empty password and a reference explain a fault and hide nothing.
    assert env[3:] == ENV[3:]
    assert run("get_resource", kind="configmap", name="settings")["object"]["data"]["DB_PASSWORD"]["fingerprint"] == mark
    assert run("describe_resource", kind="pod", name="web")["text"].count(mark) == 1
    checked = run("check_pods")
    [change] = [row for row in checked["last_rollouts"][0]["changes"] if row["field"].endswith("env")]
    assert change["after"][0]["value"]["fingerprint"] == mark != change["before"][0]["value"]["fingerprint"]
    [differs] = [row for row in checked["findings"][0]["differs_from_template"] if row["field"] == "env"]
    assert differs["template"][0]["value"]["fingerprint"] == mark != differs["pod"][0]["value"]["fingerprint"]


def test_a_description_keeps_what_explains_a_fault() -> None:
    result = cluster_tools(cluster, lambda *_: "").run({"name": "describe_resource", "arguments": {"kind": "pod", "name": "web", "namespace": "shop"}})
    assert "SecretName:  login" in result["text"] and "secret 'login'" in result["text"]


def test_an_object_that_cannot_be_read_is_not_described() -> None:
    def missing(arguments: list[str]) -> Any:
        assert arguments[0] == "get"
        return subprocess.CompletedProcess(arguments, 1, "", 'pods "web" not found')

    result = cluster_tools(missing, lambda *_: "").run({"name": "describe_resource", "arguments": {"kind": "pod", "name": "web"}})
    assert result["not_found"] is True


def run(answers: dict[str, Any], tool: str, **arguments: Any) -> dict[str, Any]:
    """One tool on one object. `describe` is refused unless it has an answer."""

    def command(given: list[str]) -> Any:
        key = "events" if given[1] == "events" else given[0]
        answer = answers.get(key, "")
        return subprocess.CompletedProcess(given, 0, answer if isinstance(answer, str) else json.dumps(answer), "")

    return cluster_tools(command, lambda *_: "").run({"name": tool, "arguments": {"kind": "webapp", "name": "web", "namespace": "shop", **arguments}})


def described_pod(env: list[dict[str, Any]], printed: str) -> str:
    pod = owned("Pod", "web", "", spec={"containers": [{"name": "app", "env": env}]})
    text = f"Name:  web\nNamespace:  shop\nLimits: 1\n    Environment:\n{printed}      LEVEL:  1\n    Mounts:  abc\n"
    result = run({"get": pod, "describe": text}, "describe_resource", kind="pod")["text"]
    assert result.startswith("Name:  web\nNamespace:  shop\nLimits: 1\n") and result.endswith("      LEVEL:  1\n    Mounts:  abc"), result
    return result


@pytest.mark.parametrize("value", ["abc", "1", "two words", "a.b*c(d", "line one\n  line two\n", '"quoted"', "a: b", "<x>\tz"])
def test_a_value_of_any_form_is_hidden_in_a_description(value: str) -> None:
    printed = "\n                ".join(value.strip().replace("\t", "   ").splitlines())
    result = described_pod([{"name": "DB_PASS", "value": value}], f"      DB_PASS:  {printed}\n")
    assert f"      DB_PASS:  <hidden, length {len(value)}, fingerprint " in result and result.count("\n") == 6


def test_names_with_a_colon_and_repeated_names_are_hidden() -> None:
    env = [{"name": "token:a", "value": "x1"}, {"name": "PASS", "value": "one"}, {"name": "PASS", "value": "two"}]
    result = described_pod(env, "      token:a:  x1\n      PASS:  one\n      PASS:  two\n      PASS:  other\n")
    marks = [line.split(":", 1)[1] for line in result.splitlines() if "hidden" in line]
    assert len(set(marks)) == 4 and "other" not in result and "x1" not in result and marks[-1].endswith("<hidden>")


def test_a_value_that_is_repeated_as_an_argument_is_hidden() -> None:
    result = described_pod([{"name": "DB_PASS", "value": SECRET}], f"      DB_PASS:  {SECRET}\n      OTHER:  --login={SECRET}!\n")
    assert SECRET not in result and "--login=<hidden" in result


@pytest.mark.parametrize("value", ["a\fsecret-1", "a\u2028secret-1", "a\rsecret-1"])
def test_a_value_that_kubectl_prints_in_another_form_is_not_searched(value: str) -> None:
    pod = owned("Pod", "web", "", spec={"containers": [{"name": "app", "env": [{"name": "DB_PASS", "value": value}]}]})
    result = run({"get": pod, "describe": "secret-1"}, "describe_resource", kind="pod")["text"]
    assert "secret-1" not in result and "DB_PASS" in result


@pytest.mark.parametrize(
    "entry",
    [
        {"value": {"inner": SECRET}},
        {"value": [SECRET]},
        {"value": [SECRET, {"deep": [SECRET]}]},
        {"value": 12345678.5},
        {"value": "Zq7", "type": "string"},
        {"value": "Zq7", "type": "string", "repeated": True},
    ],
)
@pytest.mark.parametrize("tool", ["get_resource", "describe_resource"])
def test_a_custom_resource_hides_the_whole_value(tool: str, entry: dict[str, Any]) -> None:
    entries = [{"name": "db-password", **entry}, {"name": "db-password", "value": entry["value"]}, {"name": "size", "value": "large"}]
    item = owned("WebApp", "web", "", spec={"parameters": entries})
    # What `kubectl describe` prints for such an object. It must not be used.
    text = f"Name: web\nSpec:\n  Parameters:\n    Name:  db-password\n    Type:  string\n    Value:\n      Inner:  {SECRET}\n    Value:  1.23456785e+07\n    Value:  Zq7\n"
    shown = json.dumps(run({"get": item, "describe": text, "events": "1m  Warning  BackOff"}, tool))
    assert not [part for part in (SECRET, "12345678", "1.2345", "Zq7") if part in shown], shown
    assert shown.count("fingerprint") == 2 and "large" in shown and ("BackOff" in shown) == (tool == "describe_resource")


def test_a_kind_of_another_group_is_not_taken_for_a_known_one() -> None:
    item = {**owned("Service", "web", ""), "apiVersion": "serving.example.com/v1", "spec": {"env": [{"name": "TOKEN", "value": "Zq7"}]}}
    result = run({"get": item, "describe": "Zq7"}, "describe_resource", kind="service.serving.example.com")
    assert "Zq7" not in result["text"] and result["text"].startswith("Name:  web\nNamespace:  shop\n")


# What kubectl prints for this Secret, captured from the real command. It decodes the token of a service account.
TOKEN = "eyJ.made-up.token"
TOKEN_SECRET = {
    **owned("Secret", "web", ""), "apiVersion": "v1", "type": "kubernetes.io/service-account-token",
    "data": {name: base64.b64encode(value.encode()).decode() for name, value in {"ca.crt": "made-up", "namespace": "shop", "token": TOKEN}.items()},
}
TOKEN_DESCRIBED = """\
Name:         web
Namespace:    shop
Labels:       <none>
Annotations:  kubernetes.io/service-account.name: web

Type:  kubernetes.io/service-account-token

Data
====
ca.crt:     7 bytes
namespace:  4 bytes
token:      eyJ.made-up.token
"""


@pytest.mark.parametrize("kind", ["secret", "secrets", "Secret", "SECRETS", " secret ", "secrets.v1"])
@pytest.mark.parametrize("tool", ["get_resource", "describe_resource"])
def test_the_token_of_a_service_account_is_hidden(tool: str, kind: str) -> None:
    assert TOKEN in TOKEN_DESCRIBED
    shown = json.dumps(run({"get": TOKEN_SECRET, "describe": TOKEN_DESCRIBED}, tool, kind=kind))
    assert TOKEN not in shown and TOKEN_SECRET["data"]["token"] not in shown and shown.count("fingerprint") == 3


@pytest.mark.parametrize("kind", ["secret.v1.", "secrets.v1.", "secret/web", "secrets/web"])
@pytest.mark.parametrize("tool", ["get_resource", "describe_resource"])
def test_another_spelling_of_a_kind_is_refused_before_anything_is_read(tool: str, kind: str) -> None:
    def command(given: list[str]) -> Any:
        pytest.fail(f"kubectl ran: {given}")

    with pytest.raises(ToolError, match="kind"):
        cluster_tools(command, lambda *_: "").run({"name": tool, "arguments": {"kind": kind, "name": "web", "namespace": "shop"}})


def test_a_kind_that_is_not_known_is_never_described() -> None:
    for kind, version in (("Secret", "v1"), ("secret", "v1"), ("Pod", "example.com/v1"), ("Anything", "v1"), (None, None)):
        assert not can_describe({"kind": kind, "apiVersion": version}, [])
    assert can_describe({"kind": "Pod", "apiVersion": "v1"}, [])


def test_a_reference_beside_a_literal_value_stays() -> None:
    reference = "<set to the key 'a' in secret 'login'>  Optional: false"
    env = [{"name": "DB_PASS", "value": "one"}, {"name": "password ", "value": "q7"}]
    result = described_pod(env, f"      DB_PASS:  one\n      DB_PASS:  {reference}\n      password :  q7\n")
    assert result.count(reference) == 1 and f"DB_PASS:  {reference}" in result and "q7" not in result
    literal = {"name": "DB_PASS", "value": f"{reference} and more"}
    for value in (reference, f"{reference} and more"):
        assert "login" not in described_pod([{**literal, "value": value}], f"      DB_PASS:  {value}\n")


def test_events_that_cannot_be_read_are_not_silent() -> None:
    def command(given: list[str]) -> Any:
        failed = given[1] == "events"
        return subprocess.CompletedProcess(given, int(failed), "" if failed else json.dumps(CONFIG), "forbidden" if failed else "")

    result = cluster_tools(command, lambda *_: "").run({"name": "describe_resource", "arguments": {"kind": "configmap", "name": "settings", "namespace": "shop"}})
    assert result["text"].endswith("Events:\nThey could not be read: forbidden") and SECRET not in result["text"]


# Text of a ConfigMap. Every `S1` to `S9` belongs to a credential, and `KEEP` to the next setting.
TEXTS = [
    "password: 'it''s-S1'\nlevel: KEEP",
    "PASSWORD='a'S1\nLEVEL=KEEP",
    'PASSWORD="a"S1\nLEVEL=KEEP',
    'PASSWORD="a"\'S1\'"S2"\nLEVEL=KEEP',
    'password="S1\nS2\nS3"\nlevel=KEEP',
    "password='S1\nS2'\nlevel=KEEP",
    'password="a\\"S1\nS2"\nlevel=KEEP',
    'password="""S1\n"S2" S3\nS4"""\nlevel=KEEP',
    'password="S1 without an end\nS2\nS3',
    "password: |\n  S1\n\n  S2\nlevel: KEEP",
    "db:\n  password: >-\n    S1\n    S2\n  level: KEEP",
    "users:\n- password: S1\n  level: KEEP",
    "- password:\n    S1\n  level: KEEP",
    "passwords:\n- S1\n- S2\nlevel: KEEP",
    "secret:\n  user: S1\n  other: S2\nlevel: KEEP",
    "tokens = [\n'S1',\n'S2',\n]\nlevel = KEEP",
    '{\n"token": {\n"a": "S1"\n},\n"level": "KEEP"\n}',
    "db.password=S1\\\n  S2\\\n  S3\ndb.level=KEEP",
    "export API_KEY=S1 # S2\nexport LEVEL=KEEP",
    "private_key=-----BEGIN KEY-----\nS1\n-----END KEY-----\nlevel=KEEP",
    "PASSWORD=$(cat <<END\nS1\nEND\n)",
    "password := S1 S2\r\nlevel := KEEP",
    '{"token": "S1", "host": "S2"}\nlevel: KEEP',
    "PASSWORD='a'\"'\"'S1\nS2'\nLEVEL=KEEP",
    "tokens: [S1,\nS2]\nlevel: KEEP",
    "tokens: ['S1]',\n\"S2]\", {a:\nS3}]\nlevel: KEEP",
    "- secret: {a: S1,\n  b: [S2,\n  S3]}\n  level: KEEP",
    "db: {password: S1\nS2, x: y}\nlevel: KEEP",
    "password: S1\n\n   S2\nlevel: KEEP",
]
_KEY = re.compile(r"""["']?([\w.]*(?:password|secret|token|api_key|private_key)\w*)["']?(?=\s*[:=])""", re.IGNORECASE)
# The same texts with each quote around the key, because the start of the key decides which lines belong to its value.
TEXTS = list(dict.fromkeys(form for text in TEXTS for form in (text, _KEY.sub(r'"\1"', text), _KEY.sub(r"'\1'", text))))


# `kubectl describe` is not used for a ConfigMap, so both tools hide the same object, and one text shows that.
@pytest.mark.parametrize(("tool", "text"), [*(("get_resource", text) for text in TEXTS), ("describe_resource", TEXTS[0])])
def test_the_text_of_a_configmap_hides_the_whole_value(tool: str, text: str) -> None:
    item = owned("ConfigMap", "web", "", data={"app.conf": text})
    result = run({"get": item, "describe": f"Name: web\nData\n====\napp.conf:\n----\n{text}\n"}, tool, kind="configmap")
    shown = json.dumps({**result, "object": (result.get("object") or {}).get("data")})
    assert not re.search(r"S\d", shown) and "fingerprint" in shown, shown
    assert ("KEEP" in shown) == ("KEEP" in text), shown


def test_a_binary_value_of_a_configmap_is_hidden() -> None:
    encoded = base64.b64encode(f"password={SECRET}".encode()).decode()
    item = owned("ConfigMap", "web", "", binaryData={"app.conf": encoded})
    for tool in ("get_resource", "describe_resource"):
        assert encoded not in json.dumps(run({"get": item}, tool, kind="configmap"))


def test_a_file_and_env_give_the_same_fingerprint() -> None:
    hider = Hider()
    mark = hider.fingerprint(SECRET)["fingerprint"]
    for line in (f"password: {SECRET}", f'password="{SECRET}"', f"PASSWORD='{SECRET}'", f'  "password": "{SECRET}",'):
        assert mark in hider.hide_in_text(line), line


def test_hostile_text_takes_linear_time() -> None:
    size = 300_000
    texts = ["a" * size, "pass" * size, "pass=" * size, 'password="' + "\\" * size, "password" + " " * size, "password:" + " " * size, "pass:\n" * size]
    texts += ["password" + "\t" * size + "x", "password:'\n" * size, "password: x\n" + "\n" * size, "password:\n" + "\n \n" * size, "a-" * size, "pass " * size]
    started = time.monotonic()
    for text in texts:
        Hider().hide({"kind": "ConfigMap", "data": {"file": text}})
    env = [{"name": f"PASS{number}", "value": "word " * 200 + str(number)} for number in range(400)]
    found: list[tuple[str, str]] = []
    hider = Hider()
    hider.hide(env, found)
    for text in ("      PASS1:" + " " * size, "      PASS1:\n" * size, "word " * size, "PASS1: word\n" + "  word\n" * size):
        hider.hide_in_description(text, found)
    assert time.monotonic() - started < 20
