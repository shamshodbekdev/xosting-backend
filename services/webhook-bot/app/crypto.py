"""Token encryption at rest (Fernet: AES-128-CBC + HMAC-SHA256, random IV per token).

The key lives only in .env (WEBHOOK_BOT_ENC_KEY), never in the database or Redis, so a
database or backup dump alone does not reveal any token. Several comma-separated keys
allow rotation: the first encrypts, every key decrypts.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class TokenCipher:
    def __init__(self, keys: list[str]):
        if not keys:
            raise ValueError("WEBHOOK_BOT_ENC_KEY is empty")
        self._f = MultiFernet([Fernet(k.encode()) for k in keys])

    def encrypt(self, token: str) -> bytes:
        return self._f.encrypt(token.encode())

    def decrypt(self, blob: bytes) -> str | None:
        try:
            return self._f.decrypt(bytes(blob)).decode()
        except (InvalidToken, ValueError):
            return None

    @staticmethod
    def new_key() -> str:
        return Fernet.generate_key().decode()


def mask(token: str) -> str:
    """`123456789:••••wxyz`: enough to recognise a token, never enough to use it."""
    bot_id, _, secret = token.partition(":")
    return f"{bot_id}:••••{secret[-4:]}"
