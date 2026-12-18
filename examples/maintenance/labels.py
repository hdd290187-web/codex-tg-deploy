"""A small, deliberately broken parser for the local maintenance exercise."""
from __future__ import annotations


def unique_labels(value: str) -> list[str]:
    """Return sorted, unique, non-empty labels from a comma-separated field."""
    return sorted({part.strip() for part in value.split(",")})
