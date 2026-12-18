"""Streamlined v3.0 command, <= 2-level callback, and menu routing package."""
from __future__ import annotations

from .callbacks import CallbackRouter
from .commands import (
    SUPPORTED_COMMANDS,
    TELEGRAM_MENU_COMMANDS,
    CommandRouter,
    parse_goal_arguments,
)
from .context import (
    AUXILIARY_COMMANDS,
    ConfirmEntry,
    PendingInputStore,
    RouterContext,
    extract_command,
    extract_topic_id,
    register_bot_commands,
    telegram_menu_commands,
)
from .menus import OpsMenuService, SettingsMenuService, dispatch_pending_input
from .ops_menu import UpdateLauncher

__all__ = [
    "AUXILIARY_COMMANDS",
    "CallbackRouter",
    "CommandRouter",
    "ConfirmEntry",
    "OpsMenuService",
    "PendingInputStore",
    "RouterContext",
    "SUPPORTED_COMMANDS",
    "SettingsMenuService",
    "TELEGRAM_MENU_COMMANDS",
    "UpdateLauncher",
    "dispatch_pending_input",
    "extract_command",
    "extract_topic_id",
    "register_bot_commands",
    "telegram_menu_commands",
    "parse_goal_arguments",
]
