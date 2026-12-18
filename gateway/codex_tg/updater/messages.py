"""Small stdlib-only catalogs, also loaded before the first venv exists."""
from __future__ import annotations

import argparse
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, NoReturn


def language(value: str | None = None) -> str:
    raw = value or os.getenv("CODEX_TG_LANGUAGE") or os.getenv("LC_ALL") or os.getenv("LANG") or "en"
    return "zh-CN" if raw.replace("_", "-").lower().split(".")[0].partition("-")[0] == "zh" else "en"


@lru_cache(maxsize=2)
def catalog(locale: str) -> dict[str, str]:
    path = Path(__file__).with_name("locales") / (language(locale) + ".json")
    return dict(json.loads(path.read_text(encoding="utf-8")))


def text(key: str, locale: str | None = None, **values: object) -> str:
    template = catalog(language(locale)).get(key) or catalog("en").get(key) or key
    return template.format_map(values)


class CommandParser(argparse.ArgumentParser):
    """Never echo unsupported arguments, which can contain credentials."""

    def __init__(self, *, locale: str | None = None, add_help: bool = True, **kwargs: Any) -> None:
        self.locale = language(locale)
        super().__init__(add_help=False, **kwargs)
        self._positionals.title = text("cli.positional", self.locale)
        self._optionals.title = text("cli.options", self.locale)
        if add_help:
            self.add_argument("-h", "--help", action="help", help=text("cli.help", self.locale))

    def format_help(self) -> str:
        return super().format_help().replace("usage: ", text("cli.usage", self.locale) + " ", 1)

    def error(self, message: str) -> NoReturn:
        self.exit(2, text("source.invalid", self.locale) + "\n")
