"""Streaming text buffer sanitization with stateful unclosed-PEM redaction."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .formatters import (
    _PEM_BLOCK_RE,
    _PEM_END_RE,
    _PEM_HEADER_RE,
    Sanitizer,
    truncate_line,
)

TEXT_BUFFER_LIMIT = 1200
_PEM_LINE_TAIL_LIMIT = 128

_PEM_BODY_LINE_RE = re.compile(
    r"^[ \t]*(?:(?:Proc-Type|DEK-Info):[^\r\n]*|[A-Za-z0-9+/=]{4,}|[A-Za-z0-9+/]+={1,2})?[ \t]*\r?$"
)


def append_stream_text(
    current: str,
    delta: str,
    *,
    sanitizer: Sanitizer | None,
    in_pem_block: bool = False,
    pem_line_buf: str = "",
    max_chars: int = TEXT_BUFFER_LIMIT,
) -> tuple[str, bool, str]:
    """Append streaming text while sanitizing before slicing and suppressing unclosed PEM bodies.

    Returns ``(updated_text, updated_in_pem_block, updated_pem_line_buf)``.
    """
    if not delta:
        return current, in_pem_block, pem_line_buf

    text = current
    remaining = delta
    in_pem = in_pem_block
    line_buf = pem_line_buf

    while remaining:
        if in_pem:
            line_buf += remaining
            remaining = ""
            end_match = _PEM_END_RE.search(line_buf)
            if end_match is not None:
                after = line_buf[end_match.end() :]
                in_pem = False
                line_buf = ""
                remaining = after
                continue

            if "\n" in line_buf:
                lines = line_buf.split("\n")
                tail = lines.pop()
                non_pem_idx: int | None = None
                for idx, line in enumerate(lines):
                    if not _PEM_BODY_LINE_RE.match(line):
                        non_pem_idx = idx
                        break
                if non_pem_idx is not None:
                    in_pem = False
                    rejoin_parts = lines[non_pem_idx:] + [tail]
                    line_buf = ""
                    prefix_nl = "\n" if text and not text.endswith("\n") else ""
                    remaining = prefix_nl + "\n".join(rejoin_parts)
                    continue
                line_buf = tail[-_PEM_LINE_TAIL_LIMIT:]
            elif len(line_buf) > _PEM_LINE_TAIL_LIMIT:
                line_buf = line_buf[-_PEM_LINE_TAIL_LIMIT:]
            break

        combined = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", text + remaining)
        remaining = ""
        header_match = _PEM_HEADER_RE.search(combined)
        if header_match is not None:
            before = combined[: header_match.start()]
            pem_tail = combined[header_match.end() :]
            if sanitizer is not None:
                before = sanitizer.sanitize(before)
            text = (before + "[REDACTED_PRIVATE_KEY]")[-max_chars:]
            in_pem = True
            line_buf = ""
            remaining = pem_tail
            continue

        if len(combined) > max_chars:
            if sanitizer is not None:
                combined = sanitizer.sanitize(combined)
            text = combined[-max_chars:]
        else:
            text = combined

    return text, in_pem, line_buf


@dataclass(slots=True)
class SanitizedStreamBuffer:
    """Bounded streaming buffer with sanitize-before-slice and unclosed PEM redaction."""

    text: str = ""
    in_pem_block: bool = False
    _pem_line_buf: str = ""
    max_chars: int = TEXT_BUFFER_LIMIT

    def reset(self) -> None:
        self.text = ""
        self.in_pem_block = False
        self._pem_line_buf = ""

    def append(self, delta: str, sanitizer: Sanitizer | None = None) -> None:
        self.text, self.in_pem_block, self._pem_line_buf = append_stream_text(
            self.text,
            delta,
            sanitizer=sanitizer,
            in_pem_block=self.in_pem_block,
            pem_line_buf=self._pem_line_buf,
            max_chars=self.max_chars,
        )


def append_sanitized_tail(current: str, delta: str, sanitizer: Sanitizer) -> str:
    """Stateless wrapper kept for backward compatibility (sanitizes before slicing)."""
    text, _in_pem, _buf = append_stream_text(current, delta, sanitizer=sanitizer)
    return text


def format_thinking_preview(
    raw_thinking: str,
    *,
    sanitizer: Sanitizer,
    max_len: int = 80,
) -> str:
    """Sanitize raw thinking text FIRST, then pick latest non-empty line and truncate."""
    if not raw_thinking:
        return ""
    sanitized = sanitizer.sanitize(raw_thinking)
    lines = [line.strip() for line in sanitized.splitlines() if line.strip()]
    if not lines:
        return ""
    return truncate_line(lines[-1], max_len)


def is_duplicate_thinking_tail(current: str, delta: str) -> bool:
    stripped = delta.strip()
    if not stripped:
        return False
    if len(stripped) >= 4 and current.rstrip().endswith(stripped):
        return True
    return len(delta) >= 2 and current == delta


__all__ = [
    "TEXT_BUFFER_LIMIT",
    "SanitizedStreamBuffer",
    "append_sanitized_tail",
    "append_stream_text",
    "format_thinking_preview",
    "is_duplicate_thinking_tail",
]
