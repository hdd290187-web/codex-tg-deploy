"""Request-scoped Web locale and plain-text messages shared by Jinja and JS."""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

LOCALES = ("en", "zh-CN")
LOCALE_COOKIE = "codex_deploy_locale"
_LOCALE = ContextVar("deployment_center_locale", default="en")
_ROOT = Path(__file__).with_name("locales")


def negotiate_locale(accept_language: str, preference: str | None = None) -> str:
    """Prefer an explicit choice. Respect client order for equally weighted tags."""
    if preference in LOCALES:
        return preference
    best = "en"
    best_weight = 0.0
    for entry in accept_language[:4096].split(","):
        tag, *options = entry.strip().lower().replace("_", "-").split(";")
        if not re.fullmatch(r"(?:en|zh)(?:-[a-z0-9]{1,8})*", tag.strip()):
            continue
        weight = 1.0
        for option in options:
            name, _, value = option.strip().partition("=")
            if name.strip() == "q":
                try:
                    weight = float(value)
                except ValueError:
                    weight = 0.0
        if best_weight < weight <= 1:
            best_weight = weight
            best = "zh-CN" if tag.startswith("zh") else "en"
    return best


@contextmanager
def locale_scope(locale: str) -> Iterator[None]:
    token = _LOCALE.set(locale if locale in LOCALES else "en")
    try:
        yield
    finally:
        _LOCALE.reset(token)


def current_locale() -> str:
    return _LOCALE.get()


@lru_cache(maxsize=2)
def _catalog(locale: str) -> dict[str, str]:
    path = _ROOT / f"{locale}.json"
    fallback = {} if locale == "en" else _catalog("en")
    if not path.is_file() and fallback:
        return fallback
    messages = json.loads(path.read_text(encoding="utf-8"))
    return {**fallback, **{key: value for key, value in messages.items() if value}}


def language_names() -> dict[str, str]:
    """Always show language names in their own writing system."""
    return {code: _catalog(code)["common.nativeName"] for code in LOCALES}


def t(key: str, **params: object) -> str:
    """Return plain text, with normal Jinja autoescaping at the HTML boundary."""
    messages = _catalog(current_locale())
    if "count" in params:
        form = "one" if params["count"] == 1 else "other"
        if f"{key}.{form}" in messages:
            key = f"{key}.{form}"
    return messages[key].format_map(params) if key in messages else key


def browser_messages(page: str) -> dict[str, str]:
    """Only ship messages needed by the active page, without runtime network lookups."""
    namespaces: tuple[str, ...] = ("common.", "error.", "auth.", f"{page}.")
    if page == "home":
        namespaces += ("deploy.", "stage.", "job.", "provider.", "component.", "bot.", "prompt.", "telegram.", "install.")
    return {k: v for k, v in _catalog(current_locale()).items() if k.startswith(namespaces)}


def release_label(version: str) -> str:
    if not version or version == "未发布":
        return t("component.unpublished")
    if version == "清单错误":
        return t("component.invalid")
    return f"v{version}" if version[0].isdigit() else version
