"""Shared paths and JSON writes."""

from __future__ import annotations

from pathlib import Path

import pytest

from incident_agent.remediation.remediation import load_policy
from incident_agent.shared import config
from incident_agent.shared.paths import (
    atomic_write_json,
    capture_dir,
    env_path,
    notification_stream_path,
    policy_path,
)


def test_the_notification_stream_has_its_own_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INCIDENT_HOME", str(tmp_path))
    monkeypatch.setenv("NOTIFICATION_STREAM", " ")
    assert notification_stream_path() == tmp_path / "notifications.jsonl"
    monkeypatch.setenv("NOTIFICATION_STREAM", "/state/notifications.jsonl")
    assert notification_stream_path() == Path("/state/notifications.jsonl")


def test_files_are_found_in_the_configured_folder_or_the_current_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CAPTURE_DIR")
    monkeypatch.chdir(tmp_path)
    for value, folder in (("/srv/agent", Path("/srv/agent")), (" ", tmp_path), (None, tmp_path)):
        monkeypatch.delenv("INCIDENT_HOME") if value is None else monkeypatch.setenv("INCIDENT_HOME", value)
        assert [path.relative_to(folder).as_posix() for path in (env_path(), policy_path(), capture_dir())] == [
            ".env", "remediation.policy.yaml", "capture"
        ]


def test_settings_and_policy_are_read_from_the_configured_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INCIDENT_HOME", str(tmp_path))
    monkeypatch.delenv("INCIDENT_ENV_FILE")
    monkeypatch.setenv("LLM_PROVIDER", "placeholder")  # so the value that the file sets is removed after the test
    monkeypatch.delenv("LLM_PROVIDER")
    (tmp_path / ".env").write_text("LLM_PROVIDER=gemini\n", encoding="utf-8")
    (tmp_path / "remediation.policy.yaml").write_text("mode: dry-run\nallowlist:\n  - restart_service\n", encoding="utf-8")
    config.load_dotenv()
    assert config.provider_name() == "gemini"
    assert load_policy()["allowlist"] == ["restart_service"]


def test_a_failed_write_keeps_the_old_file(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    atomic_write_json(target, {"a": 1})
    with pytest.raises(TypeError):
        atomic_write_json(target, {"a": object()})
    assert target.read_text(encoding="utf-8") == '{\n  "a": 1\n}\n'
    assert [path.name for path in tmp_path.iterdir()] == ["state.json"]
