"""Test doubles: a fake clock, a fake Telegram client and a configured Config."""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xosting_alert.alerts import AlertManager, Sender, State  # noqa: E402
from xosting_alert.config import Config  # noqa: E402

OWNER, READER, STRANGER = 6586600123, 8993053917, 111222333
TOKEN = "123456:SECRET-test-token"


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, object]] = []
        self.edits: list[tuple[int, int, str]] = []
        self.answers: list[tuple[str, str]] = []
        self.fail = False

    def send(self, chat_id, text, buttons=None):
        if self.fail:
            from xosting_alert.telegram import TelegramError
            raise TelegramError("sendMessage: network down")
        self.sent.append((chat_id, text, buttons))
        return {"message_id": len(self.sent)}

    def edit(self, chat_id, message_id, text):
        self.edits.append((chat_id, message_id, text))

    def answer_callback(self, callback_id, text=""):
        self.answers.append((callback_id, text))

    def texts(self, chat_id=None):
        return [t for c, t, _ in self.sent if chat_id is None or c == chat_id]


def make_config(**overrides) -> Config:
    cfg = Config(token=TOKEN, owner_ids={OWNER}, readonly_ids={READER}, hostname="test-host")
    cfg.units = ["nginx", "mysqld"]
    cfg.restart_whitelist = ["nginx", "exim"]
    cfg.expected_containers = ["xosting-api-1", "xosting-db-1"]
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def make_manager(cfg=None, clock=None):
    cfg = cfg or make_config()
    clock = clock or Clock()
    tmp = tempfile.mkdtemp()
    state = State(os.path.join(tmp, "state.json"))
    tg = FakeTelegram()
    sender = Sender(tg, cfg.recipients, state, cfg.tz, clock)
    return AlertManager(cfg, state, sender, clock), tg, state, clock
