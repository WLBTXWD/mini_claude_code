"""Privacy-preserving conversion of trace attributes to JSON-safe values."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any


REDACTED = "<REDACTED>"
MAX_STRING_LENGTH = 512

# These keys normally contain credentials. Token *counts* such as
# ``input_tokens`` are intentionally not included.
_SECRET_KEYS = {
    "api_key",
    "authorization",
    "password",
    "secret",
    "access_token",
    "refresh_token",
    "x-api-key",
}
_NORMALIZED_SECRET_KEYS = {item.replace("-", "_") for item in _SECRET_KEYS}
_SECRET_KEY_SUFFIXES = ("_api_key", "_password", "_secret", "_access_token", "_refresh_token")
_API_KEY_PATTERN = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")
_BEARER_PATTERN = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)


def redact_value(value: Any, *, key: str | None = None) -> Any:
    """Recursively redact secrets, truncate strings, and make values JSON-safe."""
    if key is not None:
        normalized_key = key.lower().replace("-", "_")
        if normalized_key in _NORMALIZED_SECRET_KEYS or normalized_key.endswith(_SECRET_KEY_SUFFIXES):
            return REDACTED

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        cleaned = _API_KEY_PATTERN.sub(REDACTED, value)
        cleaned = _BEARER_PATTERN.sub(f"Bearer {REDACTED}", cleaned)
        if len(cleaned) > MAX_STRING_LENGTH:
            return cleaned[:MAX_STRING_LENGTH] + "…<TRUNCATED>"
        return cleaned
    if isinstance(value, Mapping):
        return {
            str(child_key): redact_value(child_value, key=str(child_key))
            for child_key, child_value in value.items()
        }
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [redact_value(item) for item in value]
    return redact_value(str(value), key=key)
