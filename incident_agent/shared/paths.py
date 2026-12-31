"""Where the agent finds its files, and JSON writes that a reader never sees half done."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def home() -> Path:
    """The folder of the settings file, the policy, the captures, and the notification file. Never the folder of this package."""
    return Path((os.environ.get("INCIDENT_HOME") or "").strip() or Path.cwd())


def env_path() -> Path:
    return home() / ".env"


def policy_path() -> Path:
    return home() / "remediation.policy.yaml"


def capture_dir() -> Path:
    return Path(os.environ.get("CAPTURE_DIR") or home() / "capture")


def live_capture_path(investigation_id: str) -> Path:
    return capture_dir() / f"{investigation_id}-live.json"


def notification_stream_path() -> Path:
    return Path((os.environ.get("NOTIFICATION_STREAM") or "").strip() or home() / "notifications.jsonl")


def atomic_write_json(path: Path, payload: Any) -> None:
    """Replace the file in one step, so a reader never sees half of it."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
