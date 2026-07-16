"""Typed application configuration for Mini Claude Code."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml


SUPPORTED_MODELS = ("deepseek-v4-flash", "deepseek-v4-pro")
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-v4-pro"
CONFIG_DIRECTORY = ".mini_claude_code"
CONFIG_FILENAME = "config.yaml"


class ConfigError(ValueError):
    """Raised when configuration cannot be loaded safely."""


@dataclass(frozen=True)
class AppConfig:
    """Validated, query-stable application settings."""

    provider: str
    api_key: str
    base_url: str
    model: str
    max_turns: int
    verify_ssl: bool
    auto_compact_enabled: bool
    cwd: str
    project_root: str
    trace_enabled: bool = True
    trace_level: str = "info"
    config_path: str | None = None


_ALLOWED_FILE_KEYS = {
    "provider",
    "base_url",
    "model",
    "max_turns",
    "verify_ssl",
    "auto_compact_enabled",
    "trace_enabled",
    "trace_level",
}


def load_app_config(
    cwd: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load config using defaults < project YAML < environment precedence."""

    current_dir = os.path.abspath(cwd or os.getcwd())
    project_root = find_project_root(current_dir)
    env = os.environ if environ is None else environ
    config_path = Path(project_root, CONFIG_DIRECTORY, CONFIG_FILENAME)
    file_values = _load_yaml_config(config_path)

    api_key = env.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        raise ConfigError("DEEPSEEK_API_KEY must be set in the environment")

    provider = str(file_values.get("provider", "deepseek")).strip().lower()
    if provider != "deepseek":
        raise ConfigError("provider must be 'deepseek' in the current version")

    base_url = env.get(
        "DEEPSEEK_BASE_URL",
        str(file_values.get("base_url", DEFAULT_BASE_URL)),
    ).strip()
    if not base_url:
        raise ConfigError("base_url cannot be empty")

    model = env.get(
        "DEEPSEEK_MODEL",
        str(file_values.get("model", DEFAULT_MODEL)),
    ).strip()
    _validate_model(model)

    max_turns = _positive_int(
        env.get("MAX_TURNS", file_values.get("max_turns", 100)),
        "max_turns",
    )
    verify_ssl = _boolean(
        env.get(
            "MINI_CLAUDE_CODE_VERIFY_SSL",
            file_values.get("verify_ssl", True),
        ),
        "verify_ssl",
    )
    auto_compact = _boolean(
        file_values.get("auto_compact_enabled", True),
        "auto_compact_enabled",
    )
    trace_enabled = _boolean(
        env.get(
            "MINI_CLAUDE_CODE_TRACE_ENABLED",
            file_values.get("trace_enabled", True),
        ),
        "trace_enabled",
    )
    trace_level = env.get(
        "MINI_CLAUDE_CODE_TRACE_LEVEL",
        str(file_values.get("trace_level", "info")),
    ).strip().lower()
    if trace_level not in {"debug", "info", "warning", "error"}:
        raise ConfigError("trace_level must be one of: debug, info, warning, error")

    return AppConfig(
        provider=provider,
        api_key=api_key,
        base_url=base_url,
        model=model,
        max_turns=max_turns,
        verify_ssl=verify_ssl,
        auto_compact_enabled=auto_compact,
        cwd=current_dir,
        project_root=project_root,
        trace_enabled=trace_enabled,
        trace_level=trace_level,
        config_path=str(config_path) if config_path.is_file() else None,
    )


def find_project_root(start_path: str) -> str:
    """Walk upward to the nearest Git or Mini Claude Code project root."""

    current = Path(start_path).resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists() or (candidate / CONFIG_DIRECTORY).exists():
            return str(candidate)
    return str(current)


def _load_yaml_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ConfigError(f"{path} must contain a YAML mapping")
    if "api_key" in loaded:
        raise ConfigError("api_key is not allowed in config.yaml; use DEEPSEEK_API_KEY")
    unknown = sorted(set(loaded) - _ALLOWED_FILE_KEYS)
    if unknown:
        raise ConfigError(f"unknown config key(s): {', '.join(unknown)}")
    return loaded


def _validate_model(model: str) -> None:
    if model not in SUPPORTED_MODELS:
        supported = ", ".join(SUPPORTED_MODELS)
        raise ConfigError(f"unsupported model '{model}'; choose one of: {supported}")


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be a positive integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a positive integer") from exc
    if parsed <= 0:
        raise ConfigError(f"{name} must be a positive integer")
    return parsed


def _boolean(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise ConfigError(f"{name} must be a boolean")
