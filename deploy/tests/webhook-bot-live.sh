#!/usr/bin/env bash
# Live test of @xosting_webhook_bot through its real webhook, with a real test bot.
#   deploy/tests/webhook-bot-live.sh [test-token-file]   (default /root/test-bot-token.txt)
#
# Posts updates to the running container (127.0.0.1, with the secret header) as the OWNER's
# account, so every reply really goes through Telegram to the owner's chat. Then checks the
# effects: the test bot's webhook at Telegram, the database, Redis, logs, errors.
#   * the test bot's token goes in on stdin, never on a command line or in output
#   * the bot posts a marker before and after; everything between them is deleted at the end
#   * the broadcast goes to the owner only: the other users are marked unreachable for the
#     test and restored afterwards
#   * the test bot is left without a webhook; the owner's language and test rows are restored
set -Eeuo pipefail
TOKEN_FILE="${1:-/root/test-bot-token.txt}"
C="${CONTAINER:-xosting-webhook-bot-1}"
[ -r "$TOKEN_FILE" ] || { echo "cannot read $TOKEN_FILE" >&2; exit 2; }
SCRIPT="$(cat <<'PY'
import asyncio, json, os, sys, time, itertools
import aiohttp, asyncpg
from redis.asyncio import Redis
from app.crypto import TokenCipher

TEST_TOKEN = sys.stdin.readline().strip()
OUR = os.environ["WEBHOOK_BOT_TOKEN"]
SECRET = os.environ["WEBHOOK_BOT_SECRET"]
OWNER = int(os.environ["WEBHOOK_BOT_OWNER_ID"])
HOOK = "http://127.0.0.1:8080/tg/webhook"
API = "https://api.telegram.org/bot"
ids = itertools.count(int(time.time() * 1000) % 10**9)
passed = failed = 0

def ok(m):
    global passed; passed += 1; print(f"  \x1b[32mPASS\x1b[0m {m}")
def bad(m):
    global failed; failed += 1; print(f"  \x1b[31mFAIL\x1b[0m {m}")
def check(name, cond, extra=""):
    ok(name) if cond else bad(f"{name}{': ' + str(extra) if extra else ''}")

async def main():
    s = aiohttp.ClientSession()
    db = await asyncpg.connect(os.environ["WEBHOOK_BOT_DATABASE_URL"])
    r = Redis.from_url(os.environ["WEBHOOK_BOT_REDIS_URL"])
    cipher = TokenCipher(os.environ["WEBHOOK_BOT_ENC_KEY"].split(","))

    async def ours(method, **p):
        async with s.post(f"{API}{OUR}/{method}", json=p) as resp:
            return await resp.json()
    async def test_bot(method, **p):
        async with s.post(f"{API}{TEST_TOKEN}/{method}", json=p) as resp:
            return await resp.json()
    async def fsm_key(suffix):
        async for k in r.scan_iter(f"wb:fsm:*{OWNER}*:{suffix}"):
            return k
    async def fsm():
        k = await fsm_key("data")
        return json.loads(await r.get(k)) if k else {}
    async def state():
        k = await fsm_key("state")
        v = await r.get(k) if k else None
        return v.decode() if v else None
    user = {"id": OWNER, "is_bot": False, "first_name": "Owner", "language_code": "uz"}
    chat = {"id": OWNER, "type": "private"}
    async def post(update):
        update["update_id"] = next(ids)
        async with s.post(HOOK, json=update, headers={"X-Telegram-Bot-Api-Secret-Token": SECRET}) as resp:
            assert resp.status == 200, resp.status
    async def send(text, mid=None):
        mid = mid or 900000000 + next(ids) % 1000000  # not a real message: deleteMessage fails quietly
        await post({"message": {"message_id": mid, "date": int(time.time()), "chat": chat, "from": user, "text": text}})
        await asyncio.sleep(1.2)
        return mid
    async def press(data):
        panel = (await fsm()).get("panel")
        await post({"callback_query": {"id": str(next(ids)), "from": user, "chat_instance": "live", "data": data,
                    "message": {"message_id": panel, "date": int(time.time()), "chat": chat, "text": "panel"}}})
        await asyncio.sleep(1.2)
    async def ops_since(t0):
        return [(x["op"], x["ok"]) for x in await db.fetch(
            "SELECT op, ok FROM ops WHERE user_id = $1 AND created_at >= $2 ORDER BY id", OWNER, t0)]

    # ---------------------------------------------------------------- setup
    print("== setup")
    async with s.post("http://127.0.0.1:8080/tg/webhook", json={"update_id": 1}) as resp:
        check("webhook rejects a request without the secret header", resp.status in (401, 403), resp.status)
    t0 = await db.fetchval("SELECT now()")
    saved_user = await db.fetchrow("SELECT lang, save_tokens FROM users WHERE id = $1", OWNER)
    others = [x["id"] for x in await db.fetch("SELECT id FROM users WHERE id <> $1 AND NOT bot_blocked", OWNER)]
    await db.execute("UPDATE users SET bot_blocked = true WHERE id = ANY($1::bigint[])", others)
    await db.execute("UPDATE users SET lang = NULL WHERE id = $1", OWNER)
    first = (await ours("sendMessage", chat_id=OWNER, text="🧪 Avtomatik test boshlandi (bu xabarlar oʻchiriladi)"))["result"]["message_id"]
    await test_bot("deleteWebhook")
    test_me = (await test_bot("getMe"))["result"]
    try:
        # ------------------------------------------------------------ start + language
        print("== /start, language, menu")
        await send("/start")
        d = await fsm()
        check("language picker sent (panel stored)", d.get("panel"))
        await press("lang:uz")
        check("language saved", await db.fetchval("SELECT lang FROM users WHERE id = $1", OWNER) == "uz")
        panel = (await fsm()).get("panel")

        # ------------------------------------------------------------ bot info
        print("== bot info (getMe)")
        await press("a:me")
        check("waiting for a token", await state() == "W:token", await state())
        await send(TEST_TOKEN)
        check("getMe op succeeded", ("me", True) in await ops_since(t0), await ops_since(t0))
        check("panel edited in place", (await fsm()).get("panel") == panel)
        enc = await r.get(f"wb:tok:{OWNER}")
        check("session token stored encrypted with 10 min TTL",
              enc and TEST_TOKEN.encode() not in enc and 590 <= await r.ttl(f"wb:tok:{OWNER}") <= 600)
        await press("r:me")
        check("refresh works", (await ops_since(t0)).count(("me", True)) == 2)

        # ------------------------------------------------------------ webhook info
        print("== webhook info")
        await press("m:menu")
        await press("a:info")
        await press("pk:s")
        check("getWebhookInfo op succeeded", ("info", True) in await ops_since(t0))

        # ------------------------------------------------------------ set webhook wizard
        print("== set webhook wizard")
        await press("m:menu")
        await press("a:set")
        await press("pk:s")
        check("asks for the URL", await state() == "W:url", await state())
        await send("http://example.uz/hook")
        check("http:// rejected, still asking", await state() == "W:url")
        await send("https://bot.xosting.net/e2e-live-hook")
        check("options screen", ((await fsm()).get("wiz") or {}).get("url") == "https://bot.xosting.net/e2e-live-hook")
        for data in ["o:drop", "o:max", "mx:10", "o:upd", "u:none", "u:0", "u:13", "o:back", "o:sec", "s:gen", "o:next"]:
            await press(data)
        secret = (await fsm())["wiz"]["secret"]
        await press("set:go")
        info = (await test_bot("getWebhookInfo"))["result"]
        check("webhook set at Telegram", info.get("url") == "https://bot.xosting.net/e2e-live-hook", info)
        check("max_connections 10", info.get("max_connections") == 10)
        check("allowed_updates message, callback_query", info.get("allowed_updates") == ["message", "callback_query"], info.get("allowed_updates"))
        check("secret generated (48 chars)", len(secret) == 48)
        check("panel still edited in place", (await fsm()).get("panel") == panel)

        # ------------------------------------------------------------ delete webhook
        print("== delete webhook")
        await press("m:menu")
        await press("a:del")
        await press("pk:s")
        check("not deleted before confirming", (await test_bot("getWebhookInfo"))["result"]["url"] != "")
        await press("d:drop")
        await press("d:go")
        check("webhook deleted at Telegram", (await test_bot("getWebhookInfo"))["result"]["url"] == "")

        # ------------------------------------------------------------ my bots
        print("== my bots")
        await press("m:menu")
        await press("m:bots")
        await press("b:on")
        await press("a:me")
        await press("pk:new")
        await send(TEST_TOKEN)
        row = await db.fetchrow("SELECT id, token_enc, token_hint FROM saved_bots WHERE user_id = $1", OWNER)
        check("token saved encrypted", row and TEST_TOKEN.encode() not in bytes(row["token_enc"])
              and cipher.decrypt(row["token_enc"]) == TEST_TOKEN)
        check("only a masked hint is kept in clear", row and "••••" in row["token_hint"] and TEST_TOKEN not in row["token_hint"])
        await r.delete(f"wb:tok:{OWNER}")
        await press("m:menu")
        await press("a:me")
        await press(f"pk:{row['id']}")
        check("saved bot works after the session expired", (await ops_since(t0)).count(("me", True)) >= 4)
        await press("m:bots")
        await press(f"b:del:{row['id']}")
        check("saved bot deleted", not await db.fetchval("SELECT count(*) FROM saved_bots WHERE user_id = $1", OWNER))
        await press("b:off")
        await press("b:offy")

        # ------------------------------------------------------------ admin panel
        print("== admin panel")
        await send("/panel")
        for data in ["ad:stats", "ad:users"]:
            await press(data)
        await send(str(OWNER))
        for data in ["ad:set", "ad:err", "ad:ch", "ad:adm", "ad:home"]:
            await press(data)
        await press("ad:csv")
        check("admin screens rendered without errors",
              not await db.fetchval("SELECT count(*) FROM errors WHERE created_at >= $1", t0))

        # ------------------------------------------------------------ broadcast (owner only)
        print("== broadcast")
        await press("ad:bc")
        src = (await ours("sendMessage", chat_id=OWNER, text="🧪 <b>Test xabar</b> (e2e)", parse_mode="HTML"))["result"]["message_id"]
        await send("unused", mid=src)  # the admin "sends" that message as the broadcast content
        d = await fsm()
        check("broadcast content captured", (d.get("bc") or {}).get("mid") == src, d.get("bc"))
        await send("xosting.net | https://xosting.net")
        await press("ad:bcgo")
        for _ in range(30):
            b = await db.fetchrow("SELECT * FROM broadcasts ORDER BY id DESC LIMIT 1")
            if b and b["status"] != "running":
                break
            await asyncio.sleep(1)
        check("broadcast delivered to the owner only", b and b["status"] == "done" and b["total"] == 1 and b["delivered"] == 1, dict(b) if b else None)

        # ------------------------------------------------------------ summary checks
        print("== errors and logs")
        errs = await db.fetch("SELECT place, message FROM errors WHERE created_at >= $1", t0)
        check("no errors recorded during the test", not errs, [dict(e) for e in errs])
    finally:
        print("== cleanup")
        await test_bot("setWebhook", url="", allowed_updates=[])  # no webhook, default update types
        last = (await ours("sendMessage", chat_id=OWNER, text="🧪 test tugadi"))["result"]["message_id"]
        mids = list(range(first, last + 1))
        for i in range(0, len(mids), 100):
            await ours("deleteMessages", chat_id=OWNER, message_ids=mids[i:i + 100])
        await db.execute("UPDATE users SET bot_blocked = false WHERE id = ANY($1::bigint[])", others)
        await db.execute("UPDATE users SET lang = $2, save_tokens = $3 WHERE id = $1", OWNER,
                         saved_user["lang"], saved_user["save_tokens"])
        await db.execute("DELETE FROM saved_bots WHERE user_id = $1", OWNER)
        await db.execute("DELETE FROM ops WHERE user_id = $1 AND created_at >= $2", OWNER, t0)
        await db.execute("DELETE FROM broadcasts WHERE created_at >= $1", t0)
        await r.delete(f"wb:tok:{OWNER}")
        for suffix in ("data", "state"):
            k = await fsm_key(suffix)
            if k:
                await r.delete(k)
        print(f"  deleted chat messages {first}..{last}; test bot webhook removed; test rows removed")
        await s.close(); await db.close(); await r.aclose()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)

asyncio.run(main())
PY
)"
rc=0
docker exec -i -w /app "$C" python -c "$SCRIPT" < "$TOKEN_FILE" || rc=$?
n="$(docker logs "$C" 2>&1 | grep -cE '[0-9]{5,15}:[A-Za-z0-9_-]{35}' || true)"
if [ "$n" = 0 ]; then echo "  PASS no token-shaped strings in the container log"; else echo "  FAIL $n token-shaped strings in the container log"; rc=1; fi
exit $rc
