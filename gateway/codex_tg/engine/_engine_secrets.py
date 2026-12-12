"""Shared redaction for engine errors and runtime messages."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..storage.sanitize import redact_secret_patterns


def scrub_runtime_text(
    text: str,
    *direct_secrets: str | None,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Redact known runtime API keys and credential patterns from engine errors/logs."""
    found: list[str] = []
    for item in direct_secrets:
        if isinstance(item, str) and len(item) >= 6 and item not in found:
            found.append(item)
    if metadata:
        endpoint = metadata.get("endpoint")
        if isinstance(endpoint, Mapping):
            for key in ("api_key", "auth_token", "token"):
                val = endpoint.get(key)
                if isinstance(val, str) and len(val) >= 6 and val not in found:
                    found.append(val)
    cleaned = text
    for secret in sorted(found, key=len, reverse=True):
        if secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return redact_secret_patterns(cleaned)
