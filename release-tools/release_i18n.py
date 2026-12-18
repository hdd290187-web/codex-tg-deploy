"""Small, process-local message catalogs for the maintainer tools (stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any, NoReturn


def language(value: str | None = None) -> str:
    raw = (
        value
        or os.getenv("CODEX_TG_LANGUAGE")
        or os.getenv("LC_ALL")
        or os.getenv("LC_MESSAGES")
        or os.getenv("LANG")
        or "en"
    )
    return "zh-CN" if raw.lower().replace("_", "-").split(".")[0].split("-")[0] == "zh" else "en"


@lru_cache(maxsize=2)
def catalog(locale: str) -> dict[str, str]:
    resource = Path(__file__).with_name("locales") / (language(locale) + ".json")
    return dict(json.loads(resource.read_text(encoding="utf-8")))


def text(key: str, locale: str, **params: object) -> str:
    message = catalog(locale).get(key) or catalog("en").get(key) or key
    return message.format_map(params)


class ToolError(RuntimeError):
    """Render expected failures without embedding untrusted file contents or tokens."""

    def __init__(self, key: str, **params: object) -> None:
        self.key, self.params = key, params
        super().__init__(self.render("en"))

    def render(self, locale: str) -> str:
        return text(self.key, locale, **self.params)


class Parser(argparse.ArgumentParser):
    def __init__(self, locale: str = "en", **kwargs: Any) -> None:
        self.locale = locale
        super().__init__(add_help=False, allow_abbrev=False, **kwargs)
        self._positionals.title = self.t("cli.positional")
        self._optionals.title = self.t("cli.options")
        self.add_argument("-h", "--help", action="help", help=self.t("cli.help"))
        self.add_argument("--locale", choices=("en", "zh-CN"), default=locale, help=self.t("cli.locale"))

    def t(self, key: str, **params: object) -> str:
        return text(key, self.locale, **params)

    def format_help(self) -> str:
        return super().format_help().replace("usage: ", self.t("cli.usage"), 1)

    def format_usage(self) -> str:
        return super().format_usage().replace("usage: ", self.t("cli.usage"), 1)

    def error(self, message: str) -> NoReturn:
        # argparse can repeat values (including misplaced secrets). Only show known flag names.
        option = next((flag for flag in self._option_string_actions if flag.startswith("--") and flag in message), "")
        self.print_usage(sys.stderr)
        self.exit(2, self.t("cli.invalid", option=option).strip() + "\n")


def arguments(argv: Sequence[str] | None = None) -> tuple[str, list[str]]:
    """Recognize --locale before help and on either side of a subcommand."""
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--locale")
    try:
        selected, remaining = parser.parse_known_args(raw)
    except argparse.ArgumentError:
        raise SystemExit(text("cli.invalid", language(), option="--locale")) from None
    return language(selected.locale), remaining


def run(main: Callable[[], int | None]) -> NoReturn:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    locale, _ = arguments()
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception as exc:
        reason = (
            exc.render(locale)
            if isinstance(exc, ToolError)
            else text("cli.unexpected", locale, kind=type(exc).__name__)
        )
        print(text("cli.failed", locale, reason=reason), file=sys.stderr)
        raise SystemExit(1) from None
