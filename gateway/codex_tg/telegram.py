from __future__ import annotations

import asyncio
import mimetypes
import os
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .i18n import t

DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def resolve_telegram_api_base(
    env: Mapping[str, str] | None = None,
    *,
    raw: str | None = None,
) -> str:
    """Validate ``CODEX_TG_TELEGRAM_API_BASE``: HTTPS only, or loopback HTTP for local tests."""
    source = env if env is not None else os.environ
    value = raw if raw is not None else source.get("CODEX_TG_TELEGRAM_API_BASE", "")
    cleaned = value.strip().rstrip("/")
    if not cleaned:
        return DEFAULT_TELEGRAM_API_BASE
    if (any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned)
            or "\\" in cleaned or "#" in cleaned or "?" in cleaned):
        raise ValueError("CODEX_TG_TELEGRAM_API_BASE contains invalid control characters")
    parsed = urlsplit(cleaned)
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("CODEX_TG_TELEGRAM_API_BASE missing host")
    if (parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.port == 0 or parsed.netloc.endswith(":") or "%" in parsed.netloc):
        raise ValueError("CODEX_TG_TELEGRAM_API_BASE must not contain credentials, query, or fragment")
    if parsed.scheme == "https":
        return cleaned
    if parsed.scheme == "http" and parsed.hostname in _LOOPBACK_HOSTS:
        return cleaned
    raise ValueError(
        "CODEX_TG_TELEGRAM_API_BASE must use HTTPS (plaintext HTTP is only permitted for loopback hosts)"
    )


class TelegramError(RuntimeError):
    pass


class TelegramDeliveryUncertain(TelegramError):
    """Request may have succeeded; never automatically resend an ambiguous upload."""


class TelegramRateLimitError(TelegramError):
    """Raised when Telegram returns HTTP 429 and non-blocking backoff is requested."""

    def __init__(self, message: str, *, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after: float = max(0.0, float(retry_after))


def safe_error(text: str, token: str, *secrets: str) -> str:
    result = text.replace(token, "[REDACTED]") if token else text
    for secret in secrets:
        if secret and len(secret) >= 6:
            result = result.replace(secret, "[REDACTED]")
    result = re.sub(r"(?i)(authorization\s*:\s*bearer\s+)[A-Za-z0-9._~-]+", r"\1[REDACTED]", result)
    result = re.sub(r"(?<![0-9])[0-9]{6,15}:[A-Za-z0-9_-]{20,}", "[REDACTED_BOT_TOKEN]", result)
    result = re.sub(r"\bsk-[A-Za-z0-9._-]{12,}\b", "[REDACTED_API_KEY]", result)
    return result


def split_text(text: str, limit: int = 3900) -> list[str]:
    """Split plain Unicode text, preferring a line boundary without swallowing blank lines."""
    if limit < 1:
        raise ValueError("Message limit must be positive")
    text = text or t("telegram.no_reply")
    parts: list[str] = []
    start = 0
    while len(text) - start > limit:
        end = start + limit
        split = text.rfind("\n", start, end)
        if split > start and split - start >= limit // 2:
            parts.append(text[start:split])
            start = split + 1
        else:
            parts.append(text[start:end])
            start = end
    if start < len(text):
        parts.append(text[start:])
    return parts


def _validate_keyboard(keyboard: list[list[dict[str, str]]]) -> None:
    for row in keyboard:
        for button in row:
            if "callback_data" in button and not 1 <= len(button["callback_data"].encode("utf-8")) <= 64:
                raise ValueError(t("telegram.callback_length"))


def _edit_text(text: str) -> str:
    if len(text) <= 4096:
        return text or t("telegram.no_reply")
    suffix = t("progress.truncated")
    return text[: 4096 - len(suffix)] + suffix


def clean_filename(filename: str) -> str:
    name = Path(filename).name
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return name[:120] or "document.bin"


def _extract_retry_after(payload: Any, headers: Mapping[str, str]) -> float:
    raw_value: Any = None
    if isinstance(payload, Mapping):
        params = payload.get("parameters")
        if isinstance(params, Mapping) and params.get("retry_after") is not None:
            raw_value = params.get("retry_after")
    if raw_value is None:
        raw_value = headers.get("Retry-After") or headers.get("retry-after")
    if raw_value is None:
        return 2.0
    try:
        return max(0.0, float(raw_value))
    except (TypeError, ValueError):
        return 2.0


class Telegram:
    def __init__(
        self,
        token: str,
        *,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.token = token
        api_base = resolve_telegram_api_base()
        self.base = f"{api_base}/bot{token}"
        self.file_base = f"{api_base}/file/bot{token}"
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(40, connect=10),
            trust_env=False,
        )
        self._sleep: Callable[[float], Awaitable[None]] = sleeper or asyncio.sleep
        self.last_success = False
        self.last_error_code = "NOT_TESTED"

    def _network_failure(self, _exc: Exception) -> str:
        return "DIRECT_FAILED"

    async def network_status(self) -> dict[str, str]:
        return {
            "network": "DIRECT",
            "state": t("common.ok") if self.last_success else self.last_error_code,
        }

    async def close(self) -> None:
        await self.client.aclose()

    async def call(
        self,
        method: str,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        *,
        max_attempts: int = 5,
        raise_on_rate_limit: bool = False,
    ) -> Any:
        attempts = max(1, int(max_attempts))
        for attempt in range(attempts):
            try:
                if files:
                    for item in files.values():
                        if isinstance(item, tuple) and hasattr(item[1], "seek"):
                            item[1].seek(0)
                    response = await self.client.post(
                        f"{self.base}/{method}",
                        data=data or {},
                        files=files,
                        timeout=httpx.Timeout(300, connect=10),
                    )
                else:
                    response = await self.client.post(f"{self.base}/{method}", json=data or {})
                try:
                    payload: Any = response.json()
                except ValueError:
                    if response.status_code in {429} or response.status_code >= 500:
                        payload = {}
                    else:
                        raise
            except Exception as exc:
                self.last_success = False
                self.last_error_code = self._network_failure(exc)
                if files and not isinstance(
                    exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
                ):
                    raise TelegramDeliveryUncertain(t("telegram.uncertain")) from None
                if attempt == attempts - 1:
                    raise TelegramError(
                        safe_error(
                            t("telegram.network_error", code=self.last_error_code, detail=exc),
                            self.token,
                        )
                    ) from exc
                await self._sleep(float(2**attempt))
                continue

            if isinstance(payload, Mapping) and payload.get("ok"):
                self.last_success = True
                self.last_error_code = "OK"
                return payload.get("result")

            if files and response.status_code >= 500:
                raise TelegramDeliveryUncertain(t("telegram.service_error"))
            if response.status_code >= 500 and attempt < attempts - 1:
                await self._sleep(float(min(2**attempt, 10)))
                continue

            if response.status_code == 429:
                wait = _extract_retry_after(payload, response.headers)
                raw_desc = (
                    payload.get("description", t("telegram.rate_limit"))
                    if isinstance(payload, Mapping)
                    else t("telegram.rate_limit")
                )
                description = safe_error(str(raw_desc), self.token)
                if raise_on_rate_limit or attempt >= attempts - 1:
                    self.last_success = False
                    self.last_error_code = "RATE_LIMITED"
                    raise TelegramRateLimitError(description, retry_after=wait)
                await self._sleep(min(wait + 1.0, 30.0))
                continue

            raw_desc = (
                payload.get("description", t("telegram.api_failure"))
                if isinstance(payload, Mapping)
                else t("telegram.api_failure")
            )
            description = safe_error(str(raw_desc), self.token)
            self.last_success = False
            self.last_error_code = "TOKEN_ERROR" if response.status_code in {401, 404} else "API_ERROR"
            raise TelegramError(description)
        raise TelegramError(t("telegram.retry_limit"))

    async def get_updates(self, offset: int) -> list[dict[str, Any]]:
        result = await self.call(
            "getUpdates",
            {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
        )
        return list(result) if isinstance(result, list) else []

    async def get_me(self) -> dict[str, Any]:
        result = await self.call("getMe")
        return dict(result) if isinstance(result, Mapping) else {}

    async def get_webhook_info(self) -> dict[str, Any]:
        """Inspect the current webhook without changing it or dropping pending updates."""
        result = await self.call("getWebhookInfo")
        if not isinstance(result, Mapping) or not isinstance(result.get("url"), str):
            raise TelegramError(t("telegram.invalid_webhook"))
        return dict(result)

    async def delete_webhook(self) -> None:
        await self.call("deleteWebhook", {"drop_pending_updates": False})

    async def set_my_commands(
        self,
        commands: Sequence[tuple[str, str]] | Sequence[Mapping[str, str]],
        *,
        language_code: str = "",
    ) -> None:
        normalized: list[dict[str, str]] = []
        for entry in commands:
            if isinstance(entry, Mapping):
                cmd = str(entry.get("command", "")).strip().lstrip("/")
                desc = str(entry.get("description", "")).strip()
            else:
                cmd = str(entry[0]).strip().lstrip("/")
                desc = str(entry[1]).strip()
            if cmd and desc:
                normalized.append({"command": cmd[:32], "description": desc[:256]})
        payload: dict[str, Any] = {"commands": normalized}
        if language_code:
            if not re.fullmatch(r"[a-z]{2}", language_code):
                raise ValueError("Expected an ISO 639-1 language code")
            payload["language_code"] = language_code
        await self.call("setMyCommands", payload)

    async def send(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> list[int]:
        message_ids: list[int] = []
        for idx, part in enumerate(split_text(text)):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": part,
                "disable_web_page_preview": True,
            }
            if message_thread_id is not None:
                payload["message_thread_id"] = int(message_thread_id)
            if reply_to_message_id is not None and idx == 0:
                payload["reply_to_message_id"] = int(reply_to_message_id)
            result = await self.call("sendMessage", payload)
            message_ids.append(int(result["message_id"]))
        return message_ids

    async def send_keyboard(
        self,
        chat_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]],
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> int:
        _validate_keyboard(keyboard)
        parts = split_text(text)
        for idx, part in enumerate(parts[:-1]):
            await self.send(
                chat_id,
                part,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id if idx == 0 else None,
            )
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": parts[-1],
            "disable_web_page_preview": True,
            "reply_markup": {"inline_keyboard": keyboard},
        }
        if message_thread_id is not None:
            payload["message_thread_id"] = int(message_thread_id)
        if reply_to_message_id is not None and len(parts) == 1:
            payload["reply_to_message_id"] = int(reply_to_message_id)
        result = await self.call("sendMessage", payload)
        return int(result["message_id"])

    async def edit_keyboard(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        keyboard: list[list[dict[str, str]]],
        *,
        raise_on_rate_limit: bool = False,
    ) -> None:
        _validate_keyboard(keyboard)
        try:
            await self.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": _edit_text(text),
                    "disable_web_page_preview": True,
                    "reply_markup": {"inline_keyboard": keyboard},
                },
                raise_on_rate_limit=raise_on_rate_limit,
            )
        except TelegramRateLimitError:
            raise
        except TelegramError as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    async def answer_callback(
        self, callback_id: str, text: str = "", show_alert: bool = False
    ) -> None:
        await self.call(
            "answerCallbackQuery",
            {"callback_query_id": callback_id, "text": text[:180], "show_alert": show_alert},
        )

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        try:
            await self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        except TelegramError:
            # Telegram may reject deletion after its retention window or when
            # the bot lacks permission.  Secret handling still succeeds.
            return

    async def edit(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        raise_on_rate_limit: bool = False,
    ) -> None:
        try:
            await self.call(
                "editMessageText",
                {"chat_id": chat_id, "message_id": message_id, "text": _edit_text(text)},
                raise_on_rate_limit=raise_on_rate_limit,
            )
        except TelegramRateLimitError:
            raise
        except TelegramError as exc:
            if "message is not modified" not in str(exc).lower():
                raise

    async def send_document(
        self,
        chat_id: int,
        path: Path,
        caption: str = "",
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> dict[str, Any]:
        form_data: dict[str, Any] = {"chat_id": str(chat_id), "caption": caption[:900]}
        if message_thread_id is not None:
            form_data["message_thread_id"] = str(int(message_thread_id))
        if reply_to_message_id is not None:
            form_data["reply_to_message_id"] = str(int(reply_to_message_id))
        with path.open("rb") as handle:
            result = await self.call(
                "sendDocument",
                form_data,
                {
                    "document": (
                        path.name,
                        handle,
                        mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                    )
                },
            )
        if (
            not isinstance(result, dict)
            or not result.get("message_id")
            or not isinstance(result.get("document"), dict)
            or not result["document"].get("file_id")
        ):
            raise TelegramDeliveryUncertain(t("telegram.missing_receipt"))
        return result

    async def file_info(self, file_id: str) -> dict[str, Any]:
        result = await self.call("getFile", {"file_id": file_id})
        return dict(result) if isinstance(result, Mapping) else {}

    async def download(self, file_id: str, target: Path, max_bytes: int) -> None:
        info = await self.file_info(file_id)
        size = int(info.get("file_size") or 0)
        if size and size > max_bytes:
            raise TelegramError(t("telegram.oversize", limit=max_bytes // 1024 // 1024))
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + ".part")
        downloaded = 0
        try:
            async with self.client.stream("GET", f"{self.file_base}/{info['file_path']}") as response:
                response.raise_for_status()
                with temp.open("xb") as output:
                    async for chunk in response.aiter_bytes():
                        downloaded += len(chunk)
                        if downloaded > max_bytes:
                            raise TelegramError(t("telegram.download_limit"))
                        output.write(chunk)
            temp.replace(target)
            target.chmod(0o600)
            self.last_success = True
            self.last_error_code = "OK"
        except Exception as exc:
            temp.unlink(missing_ok=True)
            self.last_success = False
            self.last_error_code = self._network_failure(exc)
            raise TelegramError(
                safe_error(
                    t("telegram.download_failed", code=self.last_error_code, detail=exc),
                    self.token,
                )
            ) from exc
