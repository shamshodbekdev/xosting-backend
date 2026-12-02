"""Minimal Telegram Bot API client for @Xosting_Notice_bot (the token is never logged)."""

from __future__ import annotations

import logging
import re

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

MAX_LENGTH = 4096


class TelegramError(Exception):
    """Delivery failed."""


class TransientError(TelegramError):
    """Worth retrying: network trouble, 5xx, flood control."""

    def __init__(self, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class PermanentError(TelegramError):
    """Retrying cannot help: bad request, chat not found, bot blocked."""


class NotConfigured(TelegramError):
    """NOTICE_BOT_TOKEN is empty."""


_OPEN_TAG = re.compile(r"<(b|i|u|s|code|pre|blockquote|a)(\s[^>]*)?>")


def split_message(text: str, limit: int = MAX_LENGTH) -> list[str]:
    """Split on line boundaries into parts Telegram accepts.

    Tags open at a cut are closed at the end of the part and re-opened at the start of
    the next one, so every part stays valid HTML. A line longer than the limit is cut
    hard, but never inside an HTML entity or tag.
    """
    if len(text) <= limit:
        return [text]
    budget = limit - 120  # room for re-opened / closing tags
    parts: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= budget:
            current = candidate
            continue
        if len(line) > budget:
            line = candidate  # an over-long line fills up the current part first
        elif current:
            parts.append(current)
        while len(line) > budget:
            cut = _safe_cut(line, budget)
            parts.append(line[:cut])
            line = line[cut:]
        current = line
    if current:
        parts.append(current)
    return _balance_tags(parts)


def _safe_cut(line: str, budget: int) -> int:
    cut = budget
    amp, lt = line.rfind("&", 0, cut), line.rfind("<", 0, cut)
    if amp != -1 and ";" not in line[amp:cut]:
        cut = amp
    if lt != -1 and ">" not in line[lt:cut]:
        cut = min(cut, lt)
    return cut or budget


def _balance_tags(parts: list[str]) -> list[str]:
    out: list[str] = []
    carried: list[str] = []  # full opening tags still open
    for part in parts:
        text = "".join(carried) + part
        stack: list[str] = []
        for match in re.finditer(r"</?(b|i|u|s|code|pre|blockquote|a)(\s[^>]*)?>", text):
            if match.group(0).startswith("</"):
                if stack:
                    stack.pop()
            else:
                stack.append(match.group(0))
        closing = "".join(f"</{_OPEN_TAG.match(tag).group(1)}>" for tag in reversed(stack))
        out.append(text + closing)
        carried = stack
    return out


def send_message(chat_id: str, text: str, *, disable_preview: bool = True) -> None:
    token = settings.NOTICE_BOT_TOKEN
    if not token:
        raise NotConfigured("NOTICE_BOT_TOKEN is not set")
    url = f"{settings.NOTICE_TELEGRAM_API.rstrip('/')}/bot{token}/sendMessage"
    try:
        response = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": disable_preview,
            },
            timeout=settings.NOTICE_HTTP_TIMEOUT,
        )
    except requests.RequestException as exc:
        # str(exc) may contain the URL, and the URL contains the token.
        raise TransientError(f"network error: {type(exc).__name__}") from None
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code == 200 and body.get("ok"):
        return
    description = str(body.get("description", ""))[:200] or f"HTTP {response.status_code}"
    if response.status_code == 429:
        retry_after = (body.get("parameters") or {}).get("retry_after")
        raise TransientError(description, retry_after=int(retry_after or 5))
    if response.status_code >= 500:
        raise TransientError(description)
    raise PermanentError(description)
