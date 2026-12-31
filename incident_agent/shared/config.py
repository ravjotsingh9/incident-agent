"""The settings that the services share, from the environment. The worker also loads a .env file into it."""

from __future__ import annotations

import logging
import math
import os
import reprlib
import sys
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from incident_agent.shared.paths import env_path
from incident_agent.shared.system import ConfigurationError

PROVIDER_DEFAULTS: dict[str, dict[str, Any]] = {
    "openai": {
        "key_env": "OPENAI_API_KEY",
        "base_env": "OPENAI_BASE_URL",
        "default_base": "https://api.openai.com/v1",
        "key_optional_with_base": True,
    },
    "anthropic": {
        "key_env": "ANTHROPIC_API_KEY",
        "base_env": "ANTHROPIC_BASE_URL",
        "default_base": "https://api.anthropic.com",
        "key_optional_with_base": False,
    },
    "xai": {
        "key_env": "XAI_API_KEY",
        "base_env": "XAI_BASE_URL",
        "default_base": "https://api.x.ai/v1",
        "key_optional_with_base": False,
    },
    "gemini": {
        "key_env": "GEMINI_API_KEY",
        "base_env": "GEMINI_BASE_URL",
        "default_base": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "key_optional_with_base": False,
    },
}

ROLE_MODELS = {
    "assess": "LLM_ASSESS_MODEL",
    "subagent": "LLM_SUBAGENT_MODEL",
    "lead": "LLM_LEAD_MODEL",
    "verifier": "LLM_VERIFIER_MODEL",
}


def _models(investigate: str, verify: str) -> dict[str, str]:
    return {"assess": investigate, "subagent": investigate, "lead": investigate, "verifier": verify}


# Every default model, in one place. Last checked against each provider's model list on 2026-12-23.
DEFAULT_MODELS = {
    "openai": _models("gpt-6-luna", "gpt-6-sol"),
    "anthropic": _models("claude-haiku-5-5", "claude-sonnet-5-6"),
    "xai": _models("grok-4.3", "grok-4.7"),
    "gemini": _models("gemini-3.5-flash-lite", "gemini-3.8-flash"),
}


def load_dotenv(path: Optional[Path] = None) -> None:
    env_file = Path(path or os.environ.get("INCIDENT_ENV_FILE") or env_path())
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def configure_logging(service_name: str) -> None:
    """Send this service's log to stdout. Command-line tools print instead."""
    logging.basicConfig(
        level=logging.INFO, stream=sys.stdout, format=f"%(asctime)s %(levelname)s {service_name} %(message)s"
    )


def provider_name() -> str:
    return (os.environ.get("LLM_PROVIDER") or "openai").strip().lower()


def role_model(role: str, provider: Optional[str] = None) -> str:
    env_name = ROLE_MODELS[role]
    override = os.environ.get(env_name)
    if override:
        return override
    selected = provider or provider_name()
    defaults = DEFAULT_MODELS.get(selected) or DEFAULT_MODELS["openai"]
    return defaults[role]


def number_setting(name: str, default: float, most: float = math.inf) -> float:
    """A setting that is a number from 0, up to `most` if that is given. Empty counts as not set."""
    text = os.environ.get(name)
    if not text:
        return float(default)
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or not 0 <= value <= most:
        wanted = "of 0 or more" if most == math.inf else f"from 0 to {most:g}"
        raise ConfigurationError(f"{name} must be a number {wanted}, got {reprlib.repr(text)}")
    return value


def whole_setting(name: str, default: int, least: int = 0, most: Optional[int] = None) -> int:
    """A setting that is a whole number in a range. Empty counts as not set."""
    text = os.environ.get(name)
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        value = least - 1
    if value < least or (most is not None and value > most):
        wanted = f"of {least} or more" if most is None else f"from {least} to {most}"
        raise ConfigurationError(f"{name} must be a whole number {wanted}, got {reprlib.repr(text)}")
    return value


def check_number_settings() -> None:
    """Read every number that the services share, so a wrong one stops a service at its start."""
    cost_rates()
    alert_group_seconds()
    investigation_budget()
    compaction_chars(0)


def service_port(default: int) -> int:
    return whole_setting("PORT", default, most=65535)


def cost_rates() -> tuple[float, float]:
    return number_setting("LLM_COST_PER_1K_INPUT", 0), number_setting("LLM_COST_PER_1K_OUTPUT", 0)


def compute_cost(input_tokens: int, output_tokens: int) -> float:
    in_rate, out_rate = cost_rates()
    return (input_tokens / 1000.0) * in_rate + (output_tokens / 1000.0) * out_rate


def cost_cap_state() -> dict[str, Any]:
    """Say whether the cost cap can act. Without token rates every turn costs zero, and a cap of 0 is off."""
    budget = investigation_budget()
    active = any(rate > 0 for rate in cost_rates()) and budget["cost_cap"] > 0
    state: dict[str, Any] = {
        "token_cap": int(budget["token_cap"]),
        "call_cap": int(budget["call_cap"]),
        "cost_cap": budget["cost_cap"],
        "cost_cap_active": active,
    }
    if not active:
        state["cost_cap_note"] = "Cost cap is inactive: no token rates are configured. The token cap still applies."
    return state


def provider_settings(provider: Optional[str] = None) -> dict[str, Optional[str]]:
    selected = (provider or provider_name()).lower()
    if selected not in PROVIDER_DEFAULTS:
        raise ValueError(f"unsupported LLM provider {selected}")
    spec = PROVIDER_DEFAULTS[selected]
    base = os.environ.get(spec["base_env"]) or spec["default_base"]
    key = os.environ.get(spec["key_env"])
    return {
        "provider": selected,
        "api_key": key,
        "base_url": base,
    }


def missing_credentials(provider: Optional[str] = None) -> Optional[str]:
    settings = provider_settings(provider)
    selected = settings["provider"] or "openai"
    spec = PROVIDER_DEFAULTS[selected]
    key = settings["api_key"]
    base = settings["base_url"]
    # Only the host decides. A base without one is not a local endpoint.
    local_openai = selected == "openai" and urlparse(base or "").hostname not in {None, "api.openai.com"}
    if key:
        return None
    if spec["key_optional_with_base"] and local_openai:
        return None
    return f"missing {spec['key_env']} for provider {selected}"


def alert_group_seconds() -> float:
    """How long a new investigation waits, so related alerts can join before it starts."""
    # At most one day. The store adds it to the current time, and a very large number is no date.
    return number_setting("ALERT_GROUP_SECONDS", 30, most=86400)


def investigation_budget() -> dict[str, float]:
    return {
        "token_cap": number_setting("INVESTIGATION_TOKEN_CAP", 60000),
        "call_cap": number_setting("INVESTIGATION_CALL_CAP", 30),
        "cost_cap": number_setting("INVESTIGATION_COST_CAP", 5),
        "assess_seconds": number_setting("INVESTIGATION_ASSESS_SECONDS", 60),
        "diagnosis_seconds": number_setting("INVESTIGATION_DIAGNOSIS_SECONDS", 300),
        "progress_seconds": number_setting("INVESTIGATION_PROGRESS_SECONDS", 180),
        "subagent_cap": number_setting("INVESTIGATION_SUBAGENT_CAP", 3),
    }


def compaction_chars(default: int) -> int:
    """The length of a conversation at which old results are shortened."""
    return whole_setting("INVESTIGATION_COMPACTION_CHARS", default)


def endpoints() -> dict[str, str]:
    """The telemetry sources that investigation tools read."""
    return {
        "prometheus": os.environ.get("PROMETHEUS_URL") or "http://127.0.0.1:9090",
        "logs": os.environ.get("LOGS_URL") or "http://127.0.0.1:3101",
        "loki": os.environ.get("LOKI_URL") or "http://127.0.0.1:3100",
        "sentry": os.environ.get("SENTRY_URL") or "http://127.0.0.1:9001",
        "glitchtip": os.environ.get("GLITCHTIP_URL") or "http://127.0.0.1:9002",
        "changes": os.environ.get("CHANGE_HISTORY_URL") or "http://127.0.0.1:8086",
        "git": os.environ.get("GIT_LOCAL_URL") or "http://127.0.0.1:8087",
        # Every value but `full-telemetry` means `basic`, also `laptop`, its name in older settings.
        "telemetry_profile": os.environ.get("TELEMETRY_PROFILE") or "basic",
    }
