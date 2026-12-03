"""Formatting of Bot API results (HTML parse mode) and input validation."""

from __future__ import annotations

import json
import re
import secrets
import time
from datetime import UTC, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from .texts import t

_SITE = json.loads((Path(__file__).with_name("site_texts.json")).read_text(encoding="utf-8"))
RULES = [(re.compile(r["re"], re.IGNORECASE if "i" in r["flags"] else 0), r["key"], r["only"]) for r in _SITE["rules"]]
ERRORS: dict[str, dict[str, list[str]]] = _SITE["errors"]
FIELDS: dict[str, dict[str, str]] = _SITE["fields"]
UPDATE_TYPES: list[str] = _SITE["update_types"]
NOT_DEFAULT: set[str] = set(_SITE["not_default"])

TASHKENT = timezone(timedelta(hours=5), "Asia/Tashkent")  # no DST since 1992
PORTS = {None, 443, 80, 88, 8443}
SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_SECRET_ABC = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"  # 64: no modulo bias

ME_ORDER = [
    "id", "is_bot", "first_name", "last_name", "username", "active_usernames", "language_code",
    "can_join_groups", "can_read_all_group_messages", "supports_inline_queries", "inline_query_placeholder",
    "needs_inline_query_location", "supports_guest_queries", "can_connect_to_business", "has_main_web_app",
    "has_topics_enabled", "allows_users_to_create_topics", "has_topic_sidebar", "can_manage_bots",
    "supports_join_request_queries", "is_premium", "added_to_attachment_menu",
]  # fmt: skip
INFO_ORDER = [
    "url", "has_custom_certificate", "pending_update_count", "ip_address", "max_connections",
    "allowed_updates", "last_error_date", "last_error_message", "last_synchronization_error_date",
]  # fmt: skip


def gen_secret(n: int = 48) -> str:
    return "".join(_SECRET_ABC[b & 63] for b in secrets.token_bytes(n))


def validate_url(lang: str, value: str) -> str | None:
    v = (value or "").strip()
    if not v:
        return t(lang, "v.empty")
    if len(v) > 2048:
        return t(lang, "v.long")
    try:
        u = urlsplit(v)
        port = u.port
    except ValueError:
        return t(lang, "v.bad")
    if u.scheme.lower() != "https":
        return t(lang, "v.https")
    if not u.hostname or " " in v:
        return t(lang, "v.bad")
    if u.username or u.password:
        return t(lang, "v.creds")
    if "#" in v:
        return t(lang, "v.frag")
    if port not in PORTS:
        return t(lang, "v.port", port=port)
    return None


def valid_secret(value: str) -> bool:
    return bool(SECRET_RE.match(value or ""))


def explain(lang: str, message: str, scope: str) -> str:
    """Site explanation for an error text ('' if none matches)."""
    for rx, key, only in RULES:
        if rx.search(message or "") and (only is None or only == scope):
            what, fix = ERRORS.get(lang, ERRORS["uz"])[key]
            return f"💡 {escape(what)}\n<b>{escape(t(lang, 'how_fix'))}:</b> {escape(fix)}"
    return ""


def tashkent(ts: int) -> str:
    return datetime.fromtimestamp(ts, TASHKENT).strftime("%Y-%m-%d %H:%M:%S")


def ago(lang: str, ts: int, now: float | None = None) -> str:
    s = max(0, round((now or time.time()) - ts))
    if s < 10:
        return t(lang, "ago.now")
    if s < 60:
        return t(lang, "ago.s", n=s)
    if s < 3600:
        return t(lang, "ago.m", n=s // 60)
    if s < 86400:
        return t(lang, "ago.h", n=s // 3600)
    return t(lang, "ago.d", n=s // 86400)


def _label(lang: str, key: str) -> str:
    return FIELDS.get(lang, FIELDS["uz"]).get(key, key)


def _value(lang: str, key: str, v: object) -> str:
    if isinstance(v, bool):
        return "✅ " + t(lang, "yes") if v else "▫️ " + t(lang, "no")
    if isinstance(v, list):
        return ", ".join(f"<code>{escape(str(x))}</code>" for x in v) if v else "<code>[ ]</code>"
    if v is None or v == "":
        return "—"
    if key.endswith("_date") and isinstance(v, int):
        return f"<code>{tashkent(v)}</code> ({escape(ago(lang, v))})"
    if isinstance(v, dict):
        return f"<code>{escape(json.dumps(v, ensure_ascii=False))}</code>"
    return f"<code>{escape(str(v))}</code>"


def _rows(lang: str, obj: dict, order: list[str]) -> list[str]:
    keys = [k for k in order if k in obj] + [k for k in obj if k not in order]
    return [f"• {escape(_label(lang, k))} (<code>{k}</code>): {_value(lang, k, obj[k])}" for k in keys]


def updated_line(lang: str) -> str:
    return t(lang, "updated_at", time=datetime.now(UTC).astimezone(TASHKENT).strftime("%H:%M:%S"))


def render_me(lang: str, r: dict) -> str:
    return "\n".join([t(lang, "me_title"), "", *_rows(lang, r, ME_ORDER), "", updated_line(lang)])


def render_webhook_info(lang: str, r: dict, now: float | None = None) -> str:
    now = now or time.time()
    out = [t(lang, "info_title"), ""]
    if not r.get("url"):
        out += [t(lang, "no_webhook"), ""]
    if r.get("last_error_message"):
        d = r.get("last_error_date") or int(now)
        out.append(t(lang, "last_error", date=tashkent(d), ago=escape(ago(lang, d, now))))
        out.append(f"<code>{escape(r['last_error_message'])}</code>")
        ex = explain(lang, r["last_error_message"], "webhook")
        if ex:
            out.append(ex)
        out.append("")
    elif r.get("url"):
        out += [t(lang, "healthy"), ""]
    if r.get("last_synchronization_error_date"):
        d = r["last_synchronization_error_date"]
        out += [t(lang, "sync_error", date=tashkent(d), ago=escape(ago(lang, d, now))), ""]
    pending = r.get("pending_update_count") or 0
    recent = r.get("last_error_date") and now - r["last_error_date"] < 3600
    if r.get("url") and pending > 0 and (recent or pending >= 50):
        out += [t(lang, "pending_warn", n=pending), ""]
    out += _rows(lang, r, INFO_ORDER)
    out += ["", updated_line(lang)]
    return "\n".join(out)


def render_api_error(lang: str, resp: dict) -> str:
    desc = str(resp.get("description") or "")
    text = t(lang, "api_err", code=resp.get("error_code", "?"), desc=escape(desc))
    ex = explain(lang, desc, "api")
    if ex:
        text += "\n\n" + ex
    retry = (resp.get("parameters") or {}).get("retry_after")
    if retry:
        text += f"\n\nretry_after: {int(retry)}s"
    return text
