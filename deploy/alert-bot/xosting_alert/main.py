"""Entry point: check loop (every minute) + Telegram command loop (long polling)."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import signal
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta

from . import checks, config
from .alerts import AlertManager, Finding, Sender, SkipCheck, State, esc, human_duration
from .commands import Commands
from .telegram import RedactFilter, Telegram, TelegramError

log = logging.getLogger("xosting_alert")
ERRORS_BEFORE_ALERT = 3


class Bot:
    def __init__(self, cfg: config.Config, state: State, tg: Telegram, clock=time.time) -> None:
        self.cfg, self.state, self.tg, self.clock = cfg, state, tg, clock
        self.sender = Sender(tg, cfg.recipients, state, cfg.tz, clock)
        self.alerts = AlertManager(cfg, state, self.sender, clock)
        self.commands = Commands(cfg, tg, self.alerts, state, clock=clock)
        self.stop = threading.Event()
        self.error_counts: dict[str, int] = {}
        self.error_texts: dict[str, str] = {}

    # ------------------------------------------------------------------- boot
    def startup(self, current_boot: str | None = None) -> None:
        bid = current_boot or checks.boot_id()
        with self.state.lock:
            previous = self.state.data.get("boot_id")
            clean = self.state.data.pop("clean_shutdown", None) == previous
            self.state.data["boot_id"] = bid
        if previous and previous != bid:
            _, opts = checks.run(["findmnt", "-no", "OPTIONS", self.cfg.quota_mount], 10)
            quota = ("✅ yoqilgan" if "usrquota" in opts else
                     "❌ O'CHIQ" + (" (kutilgan: yoqilgan)" if self.cfg.quota_expected else ""))
            with open("/proc/uptime") as fh:
                up = float(fh.read().split()[0])
            details = (f"Yuklangan: {datetime.fromtimestamp(self.clock() - up, self.cfg.tz):%Y-%m-%d %H:%M} "
                       f"(Toshkent)\nDisk kvotalari: {quota}")
            if clean:
                self.alerts.event("🔄 <b>Server qayta yuklandi</b> (rejali: tizim to'g'ri "
                                  f"o'chirilgan)\n{details}", label="QAYTA YUKLASH")
            else:
                self.alerts.event("⚡️ <b>Server KUTILMAGANDA qayta yuklandi</b>: tizim to'g'ri "
                                  "o'chirilmagan (elektr, kernel panic, OOM yoki provayder "
                                  f"reset bo'lishi mumkin)\n{details}", icon="🚨",
                                  label="KUTILMAGAN QAYTA YUKLASH")
        self.state.save()

    def on_sigterm(self, *_args) -> None:
        try:
            _, text = checks.run(["systemctl", "is-system-running"], 3)
        except checks.CheckError:
            text = ""
        if text.strip() == "stopping":  # the whole system is shutting down, not just us
            with self.state.lock:
                self.state.data["clean_shutdown"] = self.state.data.get("boot_id")
            log.info("system shutdown: marked clean")
        self.state.save()
        self.stop.set()

    # ----------------------------------------------------------------- checks
    def run_checks(self, force: bool = False) -> None:
        now = self.clock()
        with self.state.lock:
            last_run = self.state.data.setdefault("last_run", {})
            check_state = self.state.data.setdefault("check_state", {})
        for name, (fn, interval) in checks.CHECKS.items():
            if not force and now - last_run.get(name, 0) < interval - 5:
                continue
            last_run[name] = now
            ctx = checks.Context(self.cfg, check_state.setdefault(name, {}), now)
            try:
                findings = fn(ctx)
            except SkipCheck as exc:
                log.info("check %s skipped: %s", name, exc)
                findings = None
            except Exception as exc:
                self.error_counts[name] = self.error_counts.get(name, 0) + 1
                self.error_texts[name] = str(exc)[:300]
                log.warning("check %s failed (%d in a row): %s", name, self.error_counts[name], exc,
                            exc_info=not isinstance(exc, checks.CheckError))
                findings = None
            else:
                self.error_counts.pop(name, None)
            if findings is not None:
                self.alerts.process(name, findings)
            for key, text, icon, label in ctx.events:
                self.alerts.event(text, key=key, icon=icon, label=label)
        self.alerts.process("selfcheck", [
            Finding(name, "warning", f"🧪 Tekshiruv ishlamayapti: <code>{esc(name)}</code>\n"
                                     f"<i>{esc(self.error_texts.get(name, ''))}</i>")
            for name, count in self.error_counts.items() if count >= ERRORS_BEFORE_ALERT])
        with self.state.lock:
            self.state.data["last_cycle"] = now
        self.sender.flush()
        self.state.save()

    def ping(self, ok: bool) -> None:
        url = self.cfg.healthchecks_url
        if not url:
            return
        try:
            req = urllib.request.Request(url if ok else url.rstrip("/") + "/fail",
                                         headers={"User-Agent": checks.UA})
            urllib.request.urlopen(req, timeout=10).close()
        except Exception as exc:
            log.warning("healthchecks ping failed: %s", exc)

    # ---------------------------------------------------------------- summary
    def summary_due(self) -> bool:
        local = datetime.fromtimestamp(self.clock(), self.cfg.tz)
        hh, mm = (int(x) for x in self.cfg.summary_time.split(":"))
        today = local.strftime("%Y-%m-%d")
        if "last_summary" not in self.state.data:
            # first start ever: the first report is at the next summary time, not right now
            self.state.data["last_summary"] = today if (local.hour, local.minute) >= (hh, mm) \
                else (local.date() - timedelta(days=1)).isoformat()
            return False
        return (local.hour, local.minute) >= (hh, mm) and self.state.data.get("last_summary") != today

    def summary_text(self) -> str:
        cs = self.state.data.get("check_state", {})
        ssh_count = cs.get("ssh", {}).get("count_today", 0)
        parts = [self.commands.status_text().replace("📊", "☀️ <b>Kunlik hisobot</b>\n📊", 1),
                 f"\n🔑 Oxirgi hisobotdan beri SSH kirishlar: {ssh_count}"]
        try:
            parts.append(self.commands.backup_text())
        except Exception as exc:
            parts.append(f"🗄 Zaxira: {esc(exc)}")
        try:
            _, q = checks.run(["exim", "-bpc"], 30)
            parts.append(f"📮 Pochta navbati: {esc(q.strip())}")
        except checks.CheckError:
            pass
        dnsbl = cs.get("dnsbl", {}).get("last", {})
        if dnsbl:
            listed = [z for z, v in dnsbl.items() if v == "listed"]
            usable = [z for z, v in dnsbl.items() if v != "unusable"]
            parts.append(f"⛔️ Qora ro'yxatlar: {len(listed)}/{len(usable)} ro'yxatda"
                         + (f" ({', '.join(esc(z) for z in listed)})" if listed else ""))
        domains = cs.get("domains", {})
        for domain, iso in domains.items():
            days = (datetime.fromisoformat(iso).timestamp() - self.clock()) / 86400
            parts.append(f"🌍 {esc(domain)}: {days:.0f} kundan keyin tugaydi")
        return "\n".join(parts)

    def maybe_summary(self) -> None:
        if not self.summary_due():
            return
        self.sender.send_all(self.summary_text())
        with self.state.lock:
            self.state.data["last_summary"] = datetime.fromtimestamp(
                self.clock(), self.cfg.tz).strftime("%Y-%m-%d")
            self.state.data.setdefault("check_state", {}).setdefault("ssh", {})["count_today"] = 0
        self.state.save()

    # ------------------------------------------------------------------ loops
    def check_loop(self) -> None:
        while not self.stop.is_set():
            ok = True
            try:
                self.run_checks()
                self.maybe_summary()
            except Exception:
                ok = False
                log.exception("check cycle failed")
            self.ping(ok)
            self.stop.wait(60 - time.time() % 60 or 60)  # align to the minute

    def poll_loop(self) -> None:
        offset = self.state.data.get("tg_offset")
        backoff = 5
        while not self.stop.is_set():
            try:
                updates = self.tg.updates(offset)
                backoff = 5
            except TelegramError as exc:
                log.warning("getUpdates: %s", exc)
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 300)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                with self.state.lock:
                    self.state.data["tg_offset"] = offset
                try:
                    self.commands.handle(update)
                except Exception:
                    log.exception("command handling failed")
            if updates:
                self.state.save()


def setup_logging(token: str, log_dir: str = config.LOG_DIR) -> None:
    os.makedirs(log_dir, mode=0o700, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    redact = RedactFilter(token)
    file_handler = logging.handlers.RotatingFileHandler(
        os.path.join(log_dir, "bot.log"), maxBytes=5_000_000, backupCount=5)
    stderr = logging.StreamHandler(sys.stderr)
    stderr.setLevel(logging.WARNING)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in (file_handler, stderr):
        handler.setFormatter(fmt)
        handler.addFilter(redact)
        root.addHandler(handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="xosting-alert")
    ap.add_argument("--config", default=config.CONFIG_FILE)
    ap.add_argument("--state-dir", default=config.STATE_DIR)
    ap.add_argument("--test-alert", action="store_true",
                    help="send one test message to every recipient and exit")
    ap.add_argument("--once", action="store_true",
                    help="run every check once and print the findings (nothing is sent)")
    args = ap.parse_args(argv)

    cfg = config.load(args.config)
    setup_logging(cfg.token)
    os.makedirs(args.state_dir, mode=0o700, exist_ok=True)

    if args.once:
        for name, (fn, _) in checks.CHECKS.items():
            ctx = checks.Context(cfg, {})
            try:
                findings = fn(ctx)
                print(f"[{name}] " + ("; ".join(f"{f.severity}: {f.text}" for f in findings) or "ok"))
            except Exception as exc:
                print(f"[{name}] ERROR {type(exc).__name__}: {exc}")
        return 0

    tg = Telegram(cfg.token)
    if args.test_alert:
        failed = 0
        for chat_id in cfg.recipients:
            role = "egasi: barcha ogohlantirish + barcha buyruqlar" if cfg.is_owner(chat_id) \
                else "barcha ogohlantirish + faqat o'qish buyruqlari"
            try:
                tg.send(chat_id, f"🧪 <b>TEST</b> · <code>{esc(cfg.hostname)}</code>\n"
                                 "Bu sinov xabari: ogohlantirish boti ishlayapti.\n"
                                 f"Sizning huquqingiz: {role}.\nBuyruqlar: /help")
                print(f"test alert delivered to {chat_id}")
            except TelegramError as exc:
                failed += 1
                print(f"test alert to {chat_id} FAILED: {exc}")
        return 1 if failed else 0

    state = State(os.path.join(args.state_dir, "state.json"))
    bot = Bot(cfg, state, tg)
    signal.signal(signal.SIGTERM, bot.on_sigterm)
    signal.signal(signal.SIGINT, bot.on_sigterm)
    log.info("starting: %d recipients, %d checks", len(cfg.recipients), len(checks.CHECKS))
    bot.startup()
    poller = threading.Thread(target=bot.poll_loop, name="telegram", daemon=True)
    poller.start()
    bot.check_loop()
    log.info("stopped")
    return 0
