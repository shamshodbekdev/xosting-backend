"""PostgreSQL (database webhook_bot_db): schema migrations and every query the bot runs.

Tokens are only ever stored in saved_bots.token_enc (Fernet ciphertext). No query used by
the admin panel selects that column.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import asyncpg

from .redact import redact

MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    CREATE TABLE users (
        id           BIGINT PRIMARY KEY,
        username     TEXT,
        first_name   TEXT,
        last_name    TEXT,
        lang         TEXT,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_seen    TIMESTAMPTZ NOT NULL DEFAULT now(),
        blocked      BOOLEAN NOT NULL DEFAULT false,   -- blocked by an admin
        bot_blocked  BOOLEAN NOT NULL DEFAULT false,   -- the user blocked this bot
        save_tokens  BOOLEAN NOT NULL DEFAULT false
    );
    CREATE INDEX users_username_idx ON users (lower(username));
    CREATE INDEX users_created_idx ON users (created_at);
    CREATE INDEX users_seen_idx ON users (last_seen);

    CREATE TABLE saved_bots (
        id           BIGSERIAL PRIMARY KEY,
        user_id      BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        bot_id       BIGINT NOT NULL,
        bot_username TEXT,
        bot_name     TEXT,
        token_enc    BYTEA NOT NULL,
        token_hint   TEXT NOT NULL,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (user_id, bot_id)
    );

    CREATE TABLE ops (
        id           BIGSERIAL PRIMARY KEY,
        user_id      BIGINT NOT NULL,
        op           TEXT NOT NULL,
        ok           BOOLEAN NOT NULL,
        error        TEXT,
        target_bot   BIGINT,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX ops_created_idx ON ops (created_at);

    CREATE TABLE settings (key TEXT PRIMARY KEY, value JSONB NOT NULL);

    CREATE TABLE channels (
        chat_id      BIGINT PRIMARY KEY,
        title        TEXT,
        username     TEXT,
        invite_link  TEXT,
        added_by     BIGINT,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    );

    CREATE TABLE admins (
        user_id      BIGINT PRIMARY KEY,
        added_by     BIGINT,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    );

    CREATE TABLE errors (
        id           BIGSERIAL PRIMARY KEY,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        place        TEXT NOT NULL,
        user_id      BIGINT,
        message      TEXT NOT NULL
    );
    CREATE INDEX errors_created_idx ON errors (created_at);

    CREATE TABLE broadcasts (
        id           BIGSERIAL PRIMARY KEY,
        admin_id     BIGINT NOT NULL,
        status       TEXT NOT NULL,
        total        INT NOT NULL DEFAULT 0,
        delivered    INT NOT NULL DEFAULT 0,
        failed       INT NOT NULL DEFAULT 0,
        blocked      INT NOT NULL DEFAULT 0,
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        finished_at  TIMESTAMPTZ
    );
    """,
]

DEFAULT_SETTINGS: dict[str, Any] = {
    "maintenance": False,
    "welcome": None,  # {"uz": "...", ...} or a plain string for every language
    "promo": None,
    "rate_per_min": 60,
    "burst_per_5s": 15,
    "channels_required": False,
}

TZ = "Asia/Tashkent"


@dataclass
class User:
    id: int
    username: str | None
    first_name: str | None
    lang: str | None
    blocked: bool
    bot_blocked: bool
    save_tokens: bool
    created_at: Any = None
    last_seen: Any = None
    last_name: str | None = None


class DB:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool
        self._settings_cache: dict[str, Any] | None = None

    @classmethod
    async def connect(cls, dsn: str) -> DB:
        dsn = dsn.replace("postgresql+asyncpg://", "postgresql://")
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=10, command_timeout=30)
        db = cls(pool)
        await db.migrate()
        return db

    async def close(self) -> None:
        await self.pool.close()

    async def migrate(self) -> None:
        async with self.pool.acquire() as c, c.transaction():
            await c.execute("SELECT pg_advisory_xact_lock(727274)")
            await c.execute("CREATE TABLE IF NOT EXISTS schema_version (version INT NOT NULL)")
            v = await c.fetchval("SELECT max(version) FROM schema_version") or 0
            for i, sql in enumerate(MIGRATIONS[v:], start=v + 1):
                await c.execute(sql)
                await c.execute("INSERT INTO schema_version VALUES ($1)", i)

    async def ping(self) -> bool:
        return await self.pool.fetchval("SELECT 1") == 1

    # ------------------------------------------------------------------ users
    async def touch_user(self, uid: int, username: str | None, first: str | None, last: str | None) -> User:
        row = await self.pool.fetchrow(
            """INSERT INTO users (id, username, first_name, last_name) VALUES ($1, $2, $3, $4)
               ON CONFLICT (id) DO UPDATE SET username = $2, first_name = $3, last_name = $4,
                   last_seen = now(), bot_blocked = false
               RETURNING id, username, first_name, last_name, lang, blocked, bot_blocked, save_tokens,
                         created_at, last_seen""",
            uid, username, first, last,
        )  # fmt: skip
        return User(**dict(row))

    async def get_user(self, uid: int) -> User | None:
        row = await self.pool.fetchrow(
            "SELECT id, username, first_name, last_name, lang, blocked, bot_blocked, save_tokens, created_at,"
            " last_seen FROM users WHERE id = $1",
            uid,
        )
        return User(**dict(row)) if row else None

    async def find_user(self, q: str) -> User | None:
        q = q.strip().lstrip("@")
        if q.lstrip("-").isdigit():
            return await self.get_user(int(q))
        row = await self.pool.fetchrow("SELECT id FROM users WHERE lower(username) = lower($1)", q)
        return await self.get_user(row["id"]) if row else None

    async def set_lang(self, uid: int, lang: str) -> None:
        await self.pool.execute("UPDATE users SET lang = $2 WHERE id = $1", uid, lang)

    async def set_blocked(self, uid: int, blocked: bool) -> None:
        await self.pool.execute("UPDATE users SET blocked = $2 WHERE id = $1", uid, blocked)

    async def set_bot_blocked(self, uid: int, value: bool) -> None:
        await self.pool.execute("UPDATE users SET bot_blocked = $2 WHERE id = $1", uid, value)

    async def set_save_tokens(self, uid: int, value: bool) -> None:
        async with self.pool.acquire() as c, c.transaction():
            await c.execute("UPDATE users SET save_tokens = $2 WHERE id = $1", uid, value)
            if not value:
                await c.execute("DELETE FROM saved_bots WHERE user_id = $1", uid)

    async def user_ops_count(self, uid: int) -> int:
        return await self.pool.fetchval("SELECT count(*) FROM ops WHERE user_id = $1", uid)

    async def broadcast_targets(self) -> list[int]:
        rows = await self.pool.fetch("SELECT id FROM users WHERE NOT blocked AND NOT bot_blocked ORDER BY id")
        return [r["id"] for r in rows]

    async def users_csv_rows(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """SELECT u.id, u.username, u.first_name, u.last_name, u.lang, u.created_at, u.last_seen,
                      u.blocked, u.bot_blocked, u.save_tokens,
                      (SELECT count(*) FROM ops o WHERE o.user_id = u.id) AS ops,
                      (SELECT count(*) FROM saved_bots s WHERE s.user_id = u.id) AS saved_bots
               FROM users u ORDER BY u.created_at"""
        )

    # ------------------------------------------------------------------ saved bots
    async def save_bot(self, uid: int, bot_id: int, username: str | None, name: str | None, enc: bytes, hint: str):
        await self.pool.execute(
            """INSERT INTO saved_bots (user_id, bot_id, bot_username, bot_name, token_enc, token_hint)
               VALUES ($1, $2, $3, $4, $5, $6)
               ON CONFLICT (user_id, bot_id) DO UPDATE SET bot_username = $3, bot_name = $4,
                   token_enc = $5, token_hint = $6""",
            uid, bot_id, username, name, enc, hint,
        )  # fmt: skip

    async def list_bots(self, uid: int) -> list[asyncpg.Record]:
        """Never includes token_enc."""
        return await self.pool.fetch(
            "SELECT id, bot_id, bot_username, bot_name, token_hint FROM saved_bots WHERE user_id = $1 ORDER BY id",
            uid,
        )

    async def bot_token_enc(self, uid: int, saved_id: int) -> asyncpg.Record | None:
        """The owner's own ciphertext, for their own requests only."""
        return await self.pool.fetchrow(
            "SELECT bot_id, bot_username, bot_name, token_enc FROM saved_bots WHERE user_id = $1 AND id = $2",
            uid, saved_id,
        )  # fmt: skip

    async def delete_bot(self, uid: int, saved_id: int) -> bool:
        r = await self.pool.execute("DELETE FROM saved_bots WHERE user_id = $1 AND id = $2", uid, saved_id)
        return r.endswith(" 1")

    # ------------------------------------------------------------------ ops / errors
    async def log_op(self, uid: int, op: str, ok: bool, error: str | None = None, target: int | None = None):
        await self.pool.execute(
            "INSERT INTO ops (user_id, op, ok, error, target_bot) VALUES ($1, $2, $3, $4, $5)",
            uid, op, ok, redact(error)[:500] if error else None, target,
        )  # fmt: skip

    async def log_error(self, place: str, message: str, uid: int | None = None) -> None:
        await self.pool.execute(
            "INSERT INTO errors (place, user_id, message) VALUES ($1, $2, $3)",
            place[:100], uid, redact(message)[:2000],
        )  # fmt: skip
        await self.pool.execute("DELETE FROM errors WHERE id < (SELECT coalesce(max(id), 0) - 1000 FROM errors)")

    async def recent_errors(self, limit: int = 15) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT created_at, place, user_id, message FROM errors ORDER BY id DESC LIMIT $1", limit
        )

    async def clear_errors(self) -> None:
        await self.pool.execute("DELETE FROM errors")

    # ------------------------------------------------------------------ stats
    async def stats(self) -> dict[str, Any]:
        day = f"date_trunc('day', now() AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}'"
        q = f"""
        SELECT
          (SELECT count(*) FROM users) AS total,
          (SELECT count(*) FROM users WHERE created_at >= {day}) AS new_today,
          (SELECT count(*) FROM users WHERE created_at >= now() - interval '7 days') AS new_week,
          (SELECT count(*) FROM users WHERE created_at >= now() - interval '30 days') AS new_month,
          (SELECT count(*) FROM users WHERE last_seen >= {day}) AS active_today,
          (SELECT count(*) FROM users WHERE last_seen >= now() - interval '7 days') AS active_week,
          (SELECT count(*) FROM users WHERE last_seen >= now() - interval '30 days') AS active_month,
          (SELECT count(*) FROM users WHERE blocked) AS blocked,
          (SELECT count(*) FROM users WHERE bot_blocked) AS bot_blocked,
          (SELECT count(*) FROM users WHERE save_tokens) AS savers,
          (SELECT count(*) FROM saved_bots) AS saved_bots
        """
        row = dict(await self.pool.fetchrow(q))
        ops = await self.pool.fetch(
            f"""SELECT op,
                   count(*) FILTER (WHERE created_at >= {day}) AS today,
                   count(*) FILTER (WHERE created_at >= now() - interval '7 days') AS week,
                   count(*) FILTER (WHERE created_at >= now() - interval '30 days') AS month,
                   count(*) FILTER (WHERE ok AND created_at >= now() - interval '30 days') AS ok_month,
                   count(*) AS total, count(*) FILTER (WHERE ok) AS ok_total
                FROM ops GROUP BY op ORDER BY op"""
        )
        row["ops"] = [dict(r) for r in ops]
        return row

    # ------------------------------------------------------------------ settings
    async def settings(self) -> dict[str, Any]:
        if self._settings_cache is None:
            rows = await self.pool.fetch("SELECT key, value FROM settings")
            s = dict(DEFAULT_SETTINGS)
            s.update({r["key"]: json.loads(r["value"]) for r in rows})
            self._settings_cache = s
        return self._settings_cache

    async def set_setting(self, key: str, value: Any) -> None:
        await self.pool.execute(
            "INSERT INTO settings (key, value) VALUES ($1, $2::jsonb) ON CONFLICT (key) DO UPDATE SET value = $2::jsonb",
            key, json.dumps(value),
        )  # fmt: skip
        self._settings_cache = None

    def invalidate_settings(self) -> None:
        self._settings_cache = None

    # ------------------------------------------------------------------ channels
    async def channels(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT chat_id, title, username, invite_link FROM channels ORDER BY created_at")

    async def add_channel(self, chat_id: int, title: str, username: str | None, link: str | None, by: int):
        await self.pool.execute(
            """INSERT INTO channels (chat_id, title, username, invite_link, added_by) VALUES ($1, $2, $3, $4, $5)
               ON CONFLICT (chat_id) DO UPDATE SET title = $2, username = $3, invite_link = $4""",
            chat_id, title, username, link, by,
        )  # fmt: skip

    async def remove_channel(self, chat_id: int) -> None:
        await self.pool.execute("DELETE FROM channels WHERE chat_id = $1", chat_id)

    # ------------------------------------------------------------------ admins
    async def seed_admins(self, ids: list[int]) -> None:
        """Adds the .env admins once; later changes are made in the panel and survive restarts."""
        async with self.pool.acquire() as c, c.transaction():
            done = await c.fetchval("SELECT value FROM settings WHERE key = 'admins_seeded'")
            if done:
                return
            for i in ids:
                await c.execute("INSERT INTO admins (user_id) VALUES ($1) ON CONFLICT DO NOTHING", i)
            await c.execute("INSERT INTO settings (key, value) VALUES ('admins_seeded', 'true') ON CONFLICT DO NOTHING")

    async def admin_ids(self) -> list[int]:
        return [r["user_id"] for r in await self.pool.fetch("SELECT user_id FROM admins ORDER BY created_at")]

    async def add_admin(self, uid: int, by: int) -> None:
        await self.pool.execute(
            "INSERT INTO admins (user_id, added_by) VALUES ($1, $2) ON CONFLICT DO NOTHING", uid, by
        )

    async def remove_admin(self, uid: int) -> None:
        await self.pool.execute("DELETE FROM admins WHERE user_id = $1", uid)

    # ------------------------------------------------------------------ broadcasts
    async def bc_create(self, admin_id: int, total: int) -> int:
        return await self.pool.fetchval(
            "INSERT INTO broadcasts (admin_id, status, total) VALUES ($1, 'running', $2) RETURNING id", admin_id, total
        )

    async def bc_update(self, bid: int, delivered: int, failed: int, blocked: int, status: str | None = None):
        await self.pool.execute(
            """UPDATE broadcasts SET delivered = $2, failed = $3, blocked = $4, status = coalesce($5, status),
                   finished_at = CASE WHEN $5::text IS NULL THEN finished_at ELSE now() END WHERE id = $1""",
            bid, delivered, failed, blocked, status,
        )  # fmt: skip

    async def bc_mark_interrupted(self) -> None:
        await self.pool.execute(
            "UPDATE broadcasts SET status = 'interrupted', finished_at = now() WHERE status = 'running'"
        )
