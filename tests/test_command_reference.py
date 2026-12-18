"""Keep both Telegram quick references in sync with the Gateway's command registry."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from codex_tg.router import SUPPORTED_COMMANDS, parse_goal_arguments, telegram_menu_commands
from codex_tg.router._ops_actions import VALID_UPDATE_MODES

DOCS = Path(__file__).resolve().parents[1] / "docs"
# Count only dedicated rows with a description. Mentions in examples can mask a missing command.
COMMAND_ROW = re.compile(r"^\|[ \t]*`(/[^`\s]+)`[ \t]*(★?)[ \t]*\|[ \t]*[^\s|].*\|[ \t]*$", re.MULTILINE)


@pytest.mark.parametrize(("filename", "locale"), [("telegram.md", "en"), ("telegram.zh-CN.md", "zh-CN")])
def test_telegram_command_reference(filename: str, locale: str) -> None:
    reference = DOCS / filename
    assert reference.is_file(), f"Missing Telegram quick reference: {reference}"
    guide = reference.read_text(encoding="utf-8")
    rows = COMMAND_ROW.findall(guide)
    commands = {command for command, _ in rows}
    assert commands == SUPPORTED_COMMANDS
    assert len(rows) == len(commands), f"Duplicate command rows in {filename}"
    menu = {command for command, star in rows if star}
    assert menu == {f"/{name}" for name, _ in telegram_menu_commands(locale)}

    # The preview is handled by the router before it considers install modes.
    assert set(re.findall(r"`/update ([^`\n]+)`", guide)) == VALID_UPDATE_MODES | {"check"}

    # An unknown flag is accepted as part of the objective. Verify the parsed limits.
    goals = [parse_goal_arguments(args) for args in re.findall(r"`/goal ([^`\n]*--[^`\n]+)`", guide)]
    for field in ("max_turns", "token_budget", "max_budget_usd", "max_runtime_seconds"):
        assert any(getattr(goal, field) is not None for goal in goals), (
            f"Missing --{field.replace('_', '-')} in {filename}"
        )
