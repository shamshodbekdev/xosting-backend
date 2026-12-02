"""Minimal Telegram Bot API client (stdlib only) and a log filter that hides the token."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any

log = logging.getLogger(__name__)
API = "https://api.telegram.org"


class TelegramError(Exception):
    pass


class RedactFilter(logging.Filter):
    """Replace secrets (the bot token) in every log record, including tracebacks."""

    def __init__(self, *secrets: str) -> None:
        super().__init__()
        self.secrets = [s for s in secrets if s]

    def _clean(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "<redacted>")
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._clean(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = self._clean(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


class Telegram:
    def __init__(self, token: str, timeout: float = 20) -> None:
        self._token = token
        self.timeout = timeout

    def call(self, method: str, http_timeout: float | None = None, **params: Any) -> Any:
        body = json.dumps({k: v for k, v in params.items() if v is not None}).encode()
        request = urllib.request.Request(
            f"{API}/bot{self._token}/{method}",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=http_timeout or self.timeout) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:  # Telegram answers errors with a JSON body
            try:
                data = json.loads(exc.read().decode())
            except Exception:
                raise TelegramError(f"{method}: HTTP {exc.code}") from None
        except Exception as exc:
            # str(exc) never contains the URL, but redact anyway
            raise TelegramError(f"{method}: {str(exc).replace(self._token, '<redacted>')}") from None
        if not data.get("ok"):
            raise TelegramError(f"{method}: {data.get('error_code')} {data.get('description')}")
        return data.get("result")

    def send(self, chat_id: int, text: str, buttons: list[list[dict]] | None = None) -> Any:
        markup = {"inline_keyboard": buttons} if buttons else None
        return self.call(
            "sendMessage",
            chat_id=chat_id,
            text=text[:4000],
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=markup,
        )

    def edit(self, chat_id: int, message_id: int, text: str) -> Any:
        return self.call(
            "editMessageText", chat_id=chat_id, message_id=message_id, text=text[:4000],
            parse_mode="HTML",
        )

    def answer_callback(self, callback_id: str, text: str = "") -> Any:
        return self.call("answerCallbackQuery", callback_query_id=callback_id, text=text or None)

    def updates(self, offset: int | None, wait: int = 50) -> list[dict]:
        # "timeout" is Telegram's long-poll time; the HTTP timeout must exceed it
        return self.call(
            "getUpdates",
            http_timeout=wait + 15,
            offset=offset,
            timeout=wait,
            allowed_updates=["message", "callback_query"],
        ) or []
