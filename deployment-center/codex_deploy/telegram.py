"""Minimal Telegram Bot API boundary for verified, explicitly authorized binding."""
from __future__ import annotations

import hashlib
import hmac
import re
from typing import Any

import httpx

from .security import install_log_redaction

BOT_TOKEN_RE = re.compile(r"[0-9]{6,15}:[A-Za-z0-9_-]{20,240}")
_USERNAME = re.compile(r"[a-zA-Z0-9_]{1,32}")


class TelegramError(RuntimeError):
    """Only stable, non-sensitive codes may cross this boundary."""


class TelegramAPI:
    def __init__(self, token: str, client: httpx.AsyncClient) -> None:
        install_log_redaction()
        if not BOT_TOKEN_RE.fullmatch(token):
            raise TelegramError("telegram.invalid_bot")
        self.token = token
        self.client = client
        self.base = f"https://api.telegram.org/bot{token}"
        self.username = ""
        self.webhook_digest = ""

    async def call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        try:
            response = await self.client.post(
                f"{self.base}/{method}", json=payload or {}, follow_redirects=False,
            )
            data = response.json()
        except (httpx.HTTPError, ValueError, UnicodeError, RecursionError):
            raise TelegramError("telegram.unavailable") from None
        if response.status_code in {401, 404}:
            raise TelegramError("telegram.invalid_bot")
        if response.status_code != 200 or not isinstance(data, dict) or data.get("ok") is not True:
            raise TelegramError("telegram.unavailable")
        return data.get("result")

    async def prepare_binding(self) -> tuple[dict[str, Any], int, bool]:
        """Inspect only. Even getUpdates can affect delivery and belongs in the CSRF-protected poll."""
        bot = await self.call("getMe")
        if (
            not isinstance(bot, dict) or bot.get("id") != int(self.token.split(":", 1)[0])
            or bot.get("is_bot") is False or not _USERNAME.fullmatch(str(bot.get("username") or ""))
        ):
            raise TelegramError("telegram.invalid_bot")
        self.username = str(bot["username"])
        info = await self.call("getWebhookInfo")
        if not isinstance(info, dict) or not isinstance(info.get("url"), str):
            raise TelegramError("telegram.unavailable")
        url = info["url"]
        self.webhook_digest = hashlib.sha256(url.encode()).hexdigest() if url else ""
        return bot, 0, bool(url)

    async def remove_webhook(self) -> None:
        if await self.call("deleteWebhook", {"drop_pending_updates": False}) is not True:
            raise TelegramError("telegram.unavailable")

    async def poll_start(self, offset: int, challenge: str) -> tuple[int, int | None, int | None]:
        if not challenge or not challenge.isascii():
            raise TelegramError("telegram.binding_required")
        updates = await self.call("getUpdates", {"offset": offset, "timeout": 1})
        if not isinstance(updates, list):
            raise TelegramError("telegram.unavailable")
        next_offset = offset
        for update in updates:
            if not isinstance(update, dict) or type(update.get("update_id")) is not int:
                continue
            update_id = update["update_id"]
            if not offset <= update_id < 2**63 - 1:
                continue
            next_offset = max(next_offset, update_id + 1)
            message = update.get("message")
            if not isinstance(message, dict) or "forward_origin" in message or "forward_date" in message:
                continue
            chat, sender = message.get("chat"), message.get("from")
            if not isinstance(chat, dict) or not isinstance(sender, dict) or sender.get("is_bot"):
                continue
            user_id = sender.get("id")
            if (type(user_id) is not int or not 0 < user_id < 2**53 or chat.get("type") != "private"
                    or type(chat.get("id")) is not int or chat["id"] != user_id):
                continue
            parts = str(message.get("text", "")).split()
            if len(parts) != 2 or not parts[1].isascii():
                continue
            command, at, recipient = parts[0].partition("@")
            if command != "/start" or (at and (not self.username or recipient.lower() != self.username.lower())):
                continue
            if hmac.compare_digest(parts[1], challenge):
                return next_offset, user_id, user_id
        return next_offset, None, None
