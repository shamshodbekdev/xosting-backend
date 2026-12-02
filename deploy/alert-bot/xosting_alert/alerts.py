"""Alert state machine, persistent state and message delivery.

Rules:
* warning   -> sent once when it starts (and again only if it ends and comes back)
* critical  -> sent when it starts, then repeated every ``critical_repeat_minutes``
* resolved  -> sent when an alert that was sent clears
* ``need``  -> a finding must be seen that many checks in a row before it is sent
               (flap protection for HTTP, load, units ...)
* mute      -> holds check alerts (they are sent when the mute ends if still active);
               events (SSH logins, security changes, reboots) are always sent
"""

from __future__ import annotations

import html
import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

log = logging.getLogger(__name__)

ICON = {"critical": "🔴", "warning": "🟡"}
LABEL = {"critical": "KRITIK", "warning": "OGOHLANTIRISH"}
OUTBOX_MAX = 100
OUTBOX_MAX_AGE = 24 * 3600


@dataclass
class Finding:
    key: str
    severity: str  # "warning" | "critical" ("ok" findings are ignored)
    text: str
    need: int = 1


class SkipCheck(Exception):
    """The check cannot judge right now (e.g. Docker is down): keep its alerts as they are."""


def esc(text: object) -> str:
    return html.escape(str(text), quote=False)


def human_duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "1 daq dan kam"
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} kun")
    if hours:
        parts.append(f"{hours} soat")
    if mins and not days:
        parts.append(f"{mins} daq")
    return " ".join(parts)


class State:
    """JSON state, written atomically. All access goes through ``lock``."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.data: dict = {}
        try:
            with open(path, encoding="utf-8") as fh:
                self.data = json.load(fh)
        except FileNotFoundError:
            pass
        except Exception:
            log.exception("state file unreadable, starting fresh: %s", path)
            os.replace(path, path + ".corrupt")

    def save(self) -> None:
        with self.lock:
            directory = os.path.dirname(self.path)
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".state.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self.data, fh, ensure_ascii=False, indent=1, sort_keys=True)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except Exception:
                os.unlink(tmp)
                raise


class Sender:
    """Delivers to every recipient; failed messages wait in the outbox and are retried."""

    def __init__(self, telegram, recipients: list[int], state: State, tz,
                 clock: Callable[[], float] = time.time) -> None:
        self.tg = telegram
        self.recipients = recipients
        self.state = state
        self.tz = tz
        self.clock = clock

    def send_all(self, text: str) -> None:
        for chat_id in self.recipients:
            self.send(chat_id, text)

    def send(self, chat_id: int, text: str) -> None:
        try:
            self.tg.send(chat_id, text)
        except Exception as exc:
            log.warning("send to %s failed, queued: %s", chat_id, exc)
            with self.state.lock:
                outbox = self.state.data.setdefault("outbox", [])
                outbox.append({"chat": chat_id, "text": text, "ts": self.clock()})
                del outbox[:-OUTBOX_MAX]

    def flush(self) -> None:
        with self.state.lock:
            pending = self.state.data.get("outbox", [])
            self.state.data["outbox"] = []
        keep = []
        for item in pending:
            if self.clock() - item["ts"] > OUTBOX_MAX_AGE:
                log.warning("dropping undelivered message older than 24h")
                continue
            stamp = datetime.fromtimestamp(item["ts"], self.tz).strftime("%H:%M")
            try:
                self.tg.send(item["chat"], f"⏳ <i>Kechikkan xabar ({stamp})</i>\n{item['text']}")
            except Exception:
                keep.append(item)
        if keep:
            with self.state.lock:
                self.state.data.setdefault("outbox", [])[:0] = keep


class AlertManager:
    def __init__(self, cfg, state: State, sender: Sender,
                 clock: Callable[[], float] = time.time) -> None:
        self.cfg = cfg
        self.state = state
        self.sender = sender
        self.clock = clock

    # ------------------------------------------------------------------ mute
    def muted_until(self) -> float:
        return float(self.state.data.get("muted_until", 0))

    def is_muted(self) -> bool:
        return self.muted_until() > self.clock()

    def mute(self, seconds: float) -> None:
        with self.state.lock:
            self.state.data["muted_until"] = self.clock() + seconds if seconds > 0 else 0
        self.state.save()

    # ---------------------------------------------------------------- alerts
    def _header(self, icon: str, label: str) -> str:
        return f"{icon} <b>{label}</b> · <code>{esc(self.cfg.hostname)}</code>\n"

    def active(self) -> dict:
        with self.state.lock:
            return dict(self.state.data.get("alerts", {}))

    def process(self, check: str, findings: list[Finding]) -> None:
        """Apply one run of ``check``. Alerts of this check missing from ``findings`` clear."""
        now = self.clock()
        muted = self.is_muted()
        repeat = self.cfg.critical_repeat_minutes * 60
        outgoing: list[str] = []
        with self.state.lock:
            alerts = self.state.data.setdefault("alerts", {})
            seen = set()
            for f in findings:
                if f.severity not in ICON:
                    continue
                key = f"{check}:{f.key}"
                seen.add(key)
                a = alerts.get(key) or {
                    "check": check, "since": now, "streak": 0, "notified": None, "last_sent": 0,
                }
                a["severity"], a["text"] = f.severity, f.text
                a["streak"] += 1
                alerts[key] = a
                if a["streak"] < f.need or muted:
                    continue
                if a["notified"] != f.severity:
                    label = LABEL[f.severity]
                    if a["notified"] == "critical":
                        label += " (kritik holatdan pasaydi)"
                    outgoing.append(self._header(ICON[f.severity], label) + f.text)
                    a["notified"], a["last_sent"] = f.severity, now
                elif f.severity == "critical" and now - a["last_sent"] >= repeat:
                    outgoing.append(
                        self._header("🔴", f"HALI HAM KRITIK · {human_duration(now - a['since'])}")
                        + f.text
                    )
                    a["last_sent"] = now
            for key in [k for k, a in alerts.items() if a["check"] == check and k not in seen]:
                a = alerts.pop(key)
                if a["notified"]:
                    duration = human_duration(now - a["since"])
                    outgoing.append(self._header("✅", f"HAL QILINDI · {duration}") + a["text"])
        for text in outgoing:
            self.sender.send_all(text)

    def event(self, text: str, key: str | None = None, dedupe_seconds: float = 600,
              icon: str = "ℹ️", label: str = "XABAR") -> None:
        """One-off notification (SSH login, security change, reboot). Never muted."""
        now = self.clock()
        if key:
            with self.state.lock:
                recent = self.state.data.setdefault("events", {})
                for k in [k for k, ts in recent.items() if now - ts > 86400]:
                    del recent[k]
                if now - recent.get(key, 0) < dedupe_seconds:
                    return
                recent[key] = now
        self.sender.send_all(self._header(icon, label) + text)
