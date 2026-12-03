"""Removes anything token-shaped from logs and stored error texts.

A Telegram bot token is `<5-15 digits>:<35 chars of [A-Za-z0-9_-]>`. The formatter redacts
the final formatted line, so messages, args, exception text and tracebacks (which can
contain request URLs like https://api.telegram.org/bot<token>/...) are all covered.
"""

from __future__ import annotations

import logging
import re

TOKEN_RE = re.compile(r"(?<![0-9])\d{5,15}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")
# A token pasted with the "bot" prefix of an API URL, or a whole API URL.
TOKEN_EXTRACT_RE = re.compile(r"^(?:https?://api\.telegram\.org/)?(?:bot)?(\d{5,15}:[A-Za-z0-9_-]{35})(?:/.*)?$")
REDACTED = "<token-redacted>"


def redact(text: object) -> str:
    return TOKEN_RE.sub(REDACTED, str(text))


def contains_token(text: str | None) -> bool:
    return bool(text) and TOKEN_RE.search(text) is not None


def extract_token(text: str | None) -> str | None:
    """The token if the whole message is one (spaces and a 'bot' prefix tolerated)."""
    if not text:
        return None
    m = TOKEN_EXTRACT_RE.match(text.strip())
    return m.group(1) if m else None


def find_token(text: str | None) -> str | None:
    """The first token-shaped string anywhere in the text: the whole @BotFather message
    ('Use this token to access the HTTP API: ...') pasted or forwarded is accepted."""
    if not text:
        return extract_token(text)
    return extract_token(text) or (m.group(0) if (m := TOKEN_RE.search(text)) else None)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class RedactingFilter(logging.Filter):
    """Also redacts the record itself, for handlers that do not use our formatter."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 - a broken format string must not drop the record
            msg = str(record.msg)
        record.msg = redact(msg)
        record.args = None
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # aiohttp's access log prints request lines; the webhook path carries no token, but
    # keep it quiet anyway.
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
