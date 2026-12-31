"""Core stands alone: its pins, and the imports it may use."""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

import pytest

import incident_agent
from incident_agent.storage import model as storage_model
from tests.conftest import ROOT

PACKAGE = ROOT / "incident_agent"
PIN = re.compile(r"freezereplay ?@ git\+[^\s@]+@([0-9a-f]{40})")


def test_the_package_needs_nothing_that_only_some_can_install() -> None:
    """PyPI refuses a direct URL, also in an extra. FreezeReplay has one, so it is installed apart."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    needed = [*project["dependencies"], *(name for names in project["optional-dependencies"].values() for name in names)]
    needed += (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert needed and not [name for name in needed if "@" in name or "freezereplay" in name.lower()]


def test_the_package_has_one_version() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert incident_agent.__version__ == project["version"]


def test_the_package_accepts_the_tested_opentelemetry_and_others() -> None:
    """An exact version in the package would conflict with every project that uses another one."""
    package, tested = ((ROOT / name).read_text(encoding="utf-8") for name in ("pyproject.toml", "requirements.txt"))
    ranges = dict(re.findall(r'"(opentelemetry-[\w-]+)>=([\d.]+),<2"', package))
    exact = dict(re.findall(r"^(opentelemetry-[\w-]+)==([\d.]+)$", tested, re.MULTILINE))
    assert ranges.keys() == exact.keys() and len(exact) == package.count('"opentelemetry-') == 3
    assert len(set(ranges.values())) == len(set(exact.values())) == 1
    for name, least in ranges.items():
        assert [int(part) for part in least.split(".")] < [int(part) for part in exact[name].split(".")] < [2]


def test_recording_is_pinned_to_one_commit() -> None:
    assert len(PIN.findall((ROOT / "requirements-recording.txt").read_text(encoding="utf-8"))) == 1


@pytest.mark.usefixtures("freezereplay")
def test_the_capture_helpers_come_from_the_installed_freezereplay() -> None:
    import freezereplay.freeze
    import freezereplay.record

    assert not [path for path in ROOT.rglob("freezereplay") if path.is_dir() and not {"node_modules", ".venv", "venv"} & set(path.parts)]
    assert Path(freezereplay.record.__file__).parent.name == "freezereplay" and ROOT not in Path(freezereplay.record.__file__).parents
    assert freezereplay.record.SCHEMA_VERSION == "freezereplay.run.v1" and freezereplay.__version__
    assert callable(freezereplay.record.setup_tracing) and callable(freezereplay.freeze.load_run)


def imported_names(package: Path, path: Path) -> set[str]:
    """Every name a module imports, at any depth and in any form."""
    parents = (package.name, *path.relative_to(package).parts[:-1])
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = ".".join([*parents[: len(parents) + 1 - node.level], *filter(None, [node.module])]) if node.level else node.module
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return names


def declared() -> set[str]:
    """The top modules of every dependency in pyproject.toml, and of FreezeReplay, which is installed apart."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    extras = project["optional-dependencies"]
    needed = [*project["dependencies"], *(name for extra, names in extras.items() if extra != "dev" for name in names)]
    names = {re.split(r"[^\w-]", item)[0] for item in needed}
    modules = {"pyyaml": "yaml"}
    return {modules.get(name, "opentelemetry" if name.startswith("opentelemetry-") else name.replace("-", "_")) for name in names} | {"freezereplay"}


def foreign_imports(package: Path) -> set[str]:
    """Imports of anything but the package, its declared dependencies, and the standard library."""
    allowed = {package.name, *declared(), *sys.stdlib_module_names}
    return {
        f"{path.relative_to(package).as_posix()}: {name.split('.')[0]}"
        for path in package.rglob("*.py")
        for name in imported_names(package, path)
        if name.split(".")[0] not in allowed
    }


def test_the_package_imports_only_itself_and_what_it_declares() -> None:
    assert foreign_imports(PACKAGE) == set()


@pytest.mark.parametrize(
    "line",
    [
        "from requests.adapters import HTTPAdapter",
        "import requests.adapters as adapters",
        "import requests",
        "def later():\n    from requests import get",
        "try:\n    import requests\nexcept ImportError:\n    pass",
    ],
)
def test_the_import_check_finds_a_planted_import(tmp_path: Path, line: str) -> None:
    package = tmp_path / "incident_agent"
    clean = "import json\nimport yaml\nfrom . import new\nfrom ..intake import new\nfrom incident_agent.intake import new\n"
    for name, text in {"intake/new.py": line, "intake/clean.py": clean, "intake/tested.py": "from tests.helpers import text"}.items():
        (package / name).parent.mkdir(parents=True, exist_ok=True)
        (package / name).write_text(text + "\n", encoding="utf-8")
    assert foreign_imports(package) == {"intake/new.py: requests", "intake/tested.py: tests"}


def test_the_package_tells_type_checkers_that_it_has_types() -> None:
    settings = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"]
    assert "py.typed" in settings["package-data"]["incident_agent"] and (PACKAGE / "py.typed").is_file()


def test_each_function_that_takes_a_store_names_the_protocol() -> None:
    found = {
        f"{path.relative_to(ROOT).as_posix()}: {ast.unparse(node.annotation) if node.annotation else 'no type'}"
        for path in PACKAGE.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.arg) and node.arg == "store"
    }
    assert found and {row.split(": ")[1] for row in found} <= {"Store", "Optional[Store]"}, found


def test_storage_names_have_one_home() -> None:
    """A name of `storage/model.py` is imported from there, and not through a store that uses it too."""
    model = {node.name for node in ast.parse((PACKAGE / "storage" / "model.py").read_text(encoding="utf-8")).body if hasattr(node, "name")}
    model |= {name for name in vars(storage_model) if name.isupper()}
    found = {
        f"{path.relative_to(ROOT).as_posix()}: {name}"
        for folder in (PACKAGE, ROOT / "tests")
        for path in folder.rglob("*.py")
        for name in imported_names(folder, path)
        if name.startswith(("incident_agent.storage.store.", "incident_agent.storage.postgres_store.")) and name.split(".")[-1] in model
    }
    assert found == set()


def test_the_console_does_not_import_the_intake_service() -> None:
    found = {name for path in (PACKAGE / "console").glob("*.py") for name in imported_names(PACKAGE, path)}
    assert "incident_agent.storage.queries.investigation_detail" in found
    assert not [name for name in found if f"{name}.".startswith("incident_agent.intake.")]


def import_order(package: Path, folder: str) -> list[str]:
    """The modules of one folder, each after those it imports. A cycle raises CycleError."""
    prefix = f"{package.name}.{folder}."
    graph = {
        path.stem: {name.removeprefix(prefix).split(".")[0] for name in imported_names(package, path) if name.startswith(prefix)}
        for path in (package / folder).glob("*.py")
    }
    return list(TopologicalSorter(graph).static_order())


def test_storage_modules_have_no_import_cycle(tmp_path: Path) -> None:
    order = import_order(PACKAGE, "storage")
    assert order.index("model") < order.index("postgres_store") < order.index("store")
    model = PACKAGE / "storage" / "model.py"
    assert not [name for name in imported_names(PACKAGE, model) if name.startswith("incident_agent")]
    folder = tmp_path / "incident_agent" / "storage"
    folder.mkdir(parents=True)
    (folder / "a.py").write_text("from incident_agent.storage.b import x\n", encoding="utf-8")
    (folder / "b.py").write_text("def later():\n    from incident_agent.storage import a\n", encoding="utf-8")
    with pytest.raises(CycleError):
        import_order(tmp_path / "incident_agent", "storage")


def test_no_module_sits_loose_at_the_top_of_the_package() -> None:
    loose = sorted(path.name for path in PACKAGE.glob("*.py") if path.name != "__init__.py")
    assert loose == [], f"move {loose} into the package for its part of the system"


def test_ci_runs_every_check_with_pinned_actions() -> None:
    texts = {path.name: path.read_text(encoding="utf-8") for path in (ROOT / ".github" / "workflows").glob("*.yml")}
    for command in ("python -m pytest", "python -m tests.mutation", "npm run openspec:validate", "run: ruff check .", "run: mypy"):
        assert command in texts["ci.yml"]
    assert {"ci.yml", "semgrep.yml"} <= set(texts)
    for name, text in texts.items():
        assert "\npermissions:\n  contents: read\n" in text, name
    # An action of this repository comes with the commit, but what it uses itself needs a pin too.
    own = {f"./{path.parent.relative_to(ROOT).as_posix()}": path.read_text(encoding="utf-8") for path in (ROOT / ".github" / "actions").rglob("action.yml")}
    for name, text in (texts | own).items():
        for used in re.findall(r"uses: (\S+)", text):
            assert used in own or re.search(r"@[0-9a-f]{40}$", used), f"{name}: {used}"
