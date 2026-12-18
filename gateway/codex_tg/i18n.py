"""Small, task-local Telegram catalogs. All text is plain text, never a template from a user."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from pathlib import Path
from string import Formatter
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if TYPE_CHECKING:
    from .storage import BatchStore, UnifiedStorage

LOCALES = ("en", "zh-CN")
_CATALOG_ROOT = Path(__file__).with_name("locales")
# Existing non-Telegram callers and upgraded installations historically speak Chinese.
_locale = ContextVar("telegram_locale", default="zh-CN")
_zone = ContextVar("telegram_timezone", default="UTC")


def normalize_locale(code: str | None) -> str:
    """Resolve Telegram's IETF language tag. Unsupported or absent tags use English."""
    language = (code or "").strip().replace("_", "-").partition("-")[0].lower()
    return "zh-CN" if language == "zh" else "en"


def current_locale() -> str:
    return _locale.get()


def current_timezone() -> str:
    return _zone.get()


@lru_cache(maxsize=2)
def _catalog(locale: str) -> dict[str, str]:
    messages: dict[str, str] = {}
    for directory in (_CATALOG_ROOT, _CATALOG_ROOT / "runtime"):
        path = directory / f"{locale}.json"
        if not path.is_file():
            continue
        values = json.loads(path.read_text(encoding="utf-8"))
        overlap = messages.keys() & values.keys()
        if overlap:
            raise ValueError(f"Duplicate translation keys in {path.name}: {sorted(overlap)}")
        messages.update(values)
    return messages


def t(key: str, /, **params: object) -> str:
    """Render named fields exactly once. Fall back to English, then the stable key."""
    locale = current_locale()
    for code in (locale, "en") if locale != "en" else (locale,):
        messages = _catalog(code)
        template = messages.get(key)
        if "count" in params:
            form = "one" if params["count"] == 1 else "other"
            template = messages.get(f"{key}.{form}") or template
        if template:
            return template.format_map(params)
    return key


@lru_cache(maxsize=1)
def _legacy_messages() -> dict[str, str]:
    # Match only complete gateway-generated messages from legacy engine/storage adapters.
    return {
        text: key
        for code in LOCALES
        for key, text in _catalog(code).items()
        if key.startswith(("legacy.", "runtime.", "goal.user_")) and "{" not in text
    }


@lru_cache(maxsize=1)
def _legacy_templates() -> tuple[tuple[str, str, str], ...]:
    # Older adapters return a fully rendered diagnostic rather than a status code.
    # Only these explicitly listed messages have one opaque, verbatim detail field.
    templates: list[tuple[str, str, str]] = []
    for key, pattern in _catalog("zh-CN").items():
        if key.startswith("legacy.") and pattern.count("{detail}") == 1:
            before, _, after = pattern.partition("{detail}")
            templates.append((key, before, after))
    return tuple(templates)


def localize_internal(text: str) -> str:
    """Localize known internal status/error strings. Do not call on user or model text."""
    key = _legacy_messages().get(text)
    if key:
        return t(key)
    if current_locale() == "en":
        for key, prefix, suffix in _legacy_templates():
            if text.startswith(prefix) and text.endswith(suffix) and len(text) > len(prefix) + len(suffix):
                return t(key, detail=text[len(prefix) : len(text) - len(suffix)])
    return text


@lru_cache(maxsize=1)
def _audit_patterns() -> list[tuple[str, re.Pattern[str]]]:
    # The local config validator returns complete, semicolon-separated sentences.
    # Prefer specific patterns (e.g. provider names) to generic field errors.
    patterns = []
    for key, text in _catalog("zh-CN").items():
        if key.startswith("audit."):
            pattern = "".join(
                re.escape(literal) + (rf"(?P<{name}>[^；\n]{{1,256}}?)" if name else "")
                for literal, name, _, _ in Formatter().parse(text)
            )
            patterns.append((key, re.compile(pattern)))
    return sorted(patterns, key=lambda item: item[1].pattern.startswith("(?P"))


def localize_config_report(text: str) -> str:
    """Translate only known internal audit sentences. Keep identifiers and values intact."""
    if current_locale() == "zh-CN":
        return text
    translated = localize_internal(text)
    if translated != text:
        return translated
    defaults = {v: k for k, v in _catalog("zh-CN").items() if k.startswith("audit_default.")}
    lines = []
    for sentence in text.split("；"):
        for key, pattern in _audit_patterns():
            match = pattern.fullmatch(sentence)
            if match:
                fields = match.groupdict()
                for name in ("model", "effort", "limit"):
                    if fields.get(name) in defaults:
                        fields[name] = t(defaults[fields[name]])
                sentence = t(key, **fields)
                break
        lines.append(sentence)
    return t("common.separator").join(lines)


@lru_cache(maxsize=64)
def timezone_info(name: str) -> tzinfo:
    """Accept local IANA data or an explicit UTC offset, including hosts without tzdata."""
    if name == "UTC":
        return timezone.utc
    offset = re.fullmatch(r"UTC([+-])(\d{2}):([0-5]\d)", name, flags=re.ASCII)
    if offset:
        minutes = int(offset[2]) * 60 + int(offset[3])
        if minutes <= 14 * 60:
            return timezone(timedelta(minutes=minutes if offset[1] == "+" else -minutes), name)
    if not re.fullmatch(r"[A-Za-z][A-Za-z_0-9+-]*(?:/[A-Za-z_0-9+-]+)+", name) or len(name) > 80:
        raise ValueError("Invalid time zone")
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        if name == "Asia/Shanghai":
            # Supported on minimal Windows installations without a system IANA database.
            return timezone(timedelta(hours=8), name)
        raise ValueError("Unknown time zone") from exc


def local_datetime(timestamp: float) -> datetime:
    return datetime.fromtimestamp(timestamp, timezone_info(current_timezone()))


@contextmanager
def locale_scope(locale: str | None, timezone: str | None = None) -> Iterator[None]:
    """Scope language and time zone to this task and any children created inside it."""
    if timezone is not None:
        timezone_info(timezone)
    locale_token = _locale.set(normalize_locale(locale))
    zone_token = _zone.set(timezone or current_timezone())
    try:
        yield
    finally:
        _zone.reset(zone_token)
        _locale.reset(locale_token)


@contextmanager
def workspace_scope(
    storage: UnifiedStorage | BatchStore,
    workspace_key: str,
    language_code: str | None = None,
) -> Iterator[None]:
    """One preference per DM or shared Topic. Only a client update seeds a new preference.

    Pass an empty string for a new Telegram user without a language tag. Background
    jobs omit the tag so they cannot pin a language before the first message.
    """
    db = storage.db
    locale_key = f"locale:{workspace_key}"
    zone_key = f"timezone:{workspace_key}"
    stored = db.get_meta(locale_key)
    if not stored and language_code is not None:
        # The gateway may receive concurrent first messages for a shared Topic.
        with db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)", (locale_key, normalize_locale(language_code))
            )
            stored = str(conn.execute("SELECT value FROM meta WHERE key=?", (locale_key,)).fetchone()[0])
    locale = normalize_locale(stored or language_code)
    zone = db.get_meta(zone_key, "UTC")
    try:
        timezone_info(zone)
    except ValueError:
        zone = "UTC"
    with locale_scope(locale, zone):
        yield
