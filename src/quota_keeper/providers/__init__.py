"""Provider adapters for Codex and Antigravity."""

from __future__ import annotations

from typing import Any

from quota_keeper.providers.antigravity import AntigravityProvider
from quota_keeper.providers.codex import CodexProvider

_SENSITIVE_KEYS = frozenset(
    {
        "email",
        "accountid",
        "account_id",
        "token",
        "access_token",
        "refresh_token",
        "apikey",
        "api_key",
        "secret",
    }
)


def redact_sensitive(obj: Any) -> Any:
    """Recursively return a deep-copied structure with sensitive keys redacted."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).lower() in _SENSITIVE_KEYS and v not in (None, ""):
                cleaned[k] = "<redacted>"
            else:
                cleaned[k] = redact_sensitive(v)
        return cleaned
    if isinstance(obj, list):
        return [redact_sensitive(item) for item in obj]
    return obj


__all__ = ["AntigravityProvider", "CodexProvider", "redact_sensitive"]
