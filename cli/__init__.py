"""Terminal interface package.

Imports stay intentionally light so the runtime can depend on typed config without
creating a CLI/core import cycle.
"""

from .config import AppConfig, ConfigError, find_project_root, load_app_config

__all__ = ["AppConfig", "ConfigError", "find_project_root", "load_app_config"]
