"""Telegram commands. Only the configured IDs are answered (private chats); everyone else
is ignored without a reply. Read-only commands for every recipient; /mute and /restart
for owners only, /restart only for whitelisted units and only after a confirmation button
pressed by the same owner within two minutes."""

from __future__ import annotations

import logging
import os
import pwd
import secrets
import time
from datetime import datetime

from . import checks
from .alerts import AlertManager, State, esc, human_duration

log = logging.getLogger(__name__)
MAX_STALE = 300          # ignore commands older than this (e.g. queued while the bot was down)
CONFIRM_SECONDS = 120
MAX_MUTE = 7 * 86400

HELP_READ = (
    "/status: umumiy holat va faol ogohlantirishlar\n"
    "/disk: disk, inode va mijoz kvotalari\n"
    "/services: xizmatlar va konteynerlar\n"
    "/top: eng ko'p CPU/RAM ishlatayotgan jarayonlar\n"
    "/bans: fail2ban bloklagan IP lar\n"
    "/mailq: pochta navbati\n"
    "/backup: oxirgi zaxira nusxa"
)
HELP_OWNER = (
    "\n/mute &lt;vaqt&gt;: ogohlantirishlarni vaqtincha o'chirish (30m, 2h, 1d; /mute off)\n"
    "/restart &lt;xizmat&gt;: xizmatni qayta ishga tushirish (tasdiqlash bilan)"
)


def pre(text: str) -> str:
    return f"<pre>{esc(text.strip()[:3500])}</pre>"


class Commands:
    def __init__(self, cfg, tg, alerts: AlertManager, state: State, runner=checks.run,
                 clock=time.time) -> None:
        self.cfg = cfg
        self.tg = tg
        self.alerts = alerts
        self.state = state
        self.run = runner
        self.clock = clock
        self.pending: dict[str, dict] = {}

    # ------------------------------------------------------------------ dispatch
    def handle(self, update: dict) -> None:
        if "callback_query" in update:
            self._callback(update["callback_query"])
            return
        msg = update.get("message") or {}
        chat, user = msg.get("chat") or {}, msg.get("from") or {}
        uid = user.get("id")
        if chat.get("type") != "private" or chat.get("id") != uid or not self.cfg.is_allowed(uid):
            log.info("ignored update from user %s chat %s", uid, chat.get("id"))
            return
        if self.clock() - msg.get("date", 0) > MAX_STALE:
            log.info("ignored stale command from %s", uid)
            return
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            self.tg.send(uid, self.help_text(uid))
            return
        cmd, *args = text.split()
        cmd = cmd.split("@")[0].lower()
        log.info("command %s from %s", cmd, uid)
        read_only = {
            "/start": lambda: self.help_text(uid), "/help": lambda: self.help_text(uid),
            "/status": self.status_text, "/disk": self.disk_text,
            "/services": self.services_text, "/top": self.top_text, "/bans": self.bans_text,
            "/mailq": self.mailq_text, "/backup": self.backup_text,
        }
        if cmd in read_only:
            try:
                reply = read_only[cmd]()
            except Exception as exc:
                log.exception("command %s failed", cmd)
                reply = f"❌ Buyruq bajarilmadi: {esc(exc)}"
            self.tg.send(uid, reply)
        elif cmd in ("/mute", "/restart"):
            if not self.cfg.is_owner(uid):
                self.tg.send(uid, "⛔️ Bu buyruq faqat server egasi uchun.")
            elif cmd == "/mute":
                self._mute(uid, args)
            else:
                self._restart_request(uid, args)
        else:
            self.tg.send(uid, "Noma'lum buyruq.\n\n" + self.help_text(uid))

    def help_text(self, uid: int) -> str:
        role = "egasi" if self.cfg.is_owner(uid) else "faqat o'qish"
        return (f"🤖 <b>{esc(self.cfg.hostname)}</b> ogohlantirish boti (huquq: {role})\n\n"
                + HELP_READ + (HELP_OWNER if self.cfg.is_owner(uid) else ""))

    # ---------------------------------------------------------------- write actions
    def _mute(self, uid: int, args: list[str]) -> None:
        if not args:
            until = self.alerts.muted_until()
            state = (f"o'chirilgan: {self._local(until)} gacha" if self.alerts.is_muted()
                     else "yoqilgan")
            self.tg.send(uid, f"Ogohlantirishlar {state}.\nMasalan: /mute 30m, /mute 2h, /mute off")
            return
        if args[0].lower() in ("off", "0", "yoq", "bekor"):
            self.alerts.mute(0)
            self.alerts.sender.send_all("🔔 Ogohlantirishlar qayta yoqildi.")
            return
        seconds = checks.parse_duration(args[0])
        if not seconds or seconds > MAX_MUTE:
            self.tg.send(uid, "Vaqt noto'g'ri. Masalan: 30m, 2h, 1d (ko'pi bilan 7 kun).")
            return
        self.alerts.mute(seconds)
        self.alerts.sender.send_all(
            f"🔕 Ogohlantirishlar {self._local(self.clock() + seconds)} gacha o'chirildi "
            f"({human_duration(seconds)}). Kritik muammolar mute tugagach yana yuboriladi; "
            "SSH kirish va xavfsizlik xabarlari o'chirilmaydi. /mute off: qayta yoqish")

    def _restart_request(self, uid: int, args: list[str]) -> None:
        allowed = self.cfg.restart_whitelist
        if not args or args[0] not in allowed:
            self.tg.send(uid, "Qaysi xizmat? Ruxsat etilganlar:\n"
                              + " ".join(f"<code>{esc(u)}</code>" for u in allowed))
            return
        unit = args[0]
        nonce = secrets.token_hex(8)
        now = self.clock()
        self.pending = {k: v for k, v in self.pending.items() if v["expires"] > now}
        self.pending[nonce] = {"unit": unit, "user": uid, "expires": now + CONFIRM_SECONDS}
        self.tg.send(uid, f"⚠️ <code>{esc(unit)}</code> qayta ishga tushirilsinmi?\n"
                          f"{CONFIRM_SECONDS // 60} daqiqa ichida tasdiqlang.",
                     buttons=[[{"text": "✅ Ha, qayta ishga tushirish", "callback_data": f"rs:{nonce}"},
                               {"text": "✖️ Bekor qilish", "callback_data": f"rc:{nonce}"}]])

    def _callback(self, cq: dict) -> None:
        uid = (cq.get("from") or {}).get("id")
        if not self.cfg.is_owner(uid):
            log.info("ignored button press from %s", uid)
            return
        action, _, nonce = (cq.get("data") or "").partition(":")
        message = cq.get("message") or {}
        chat_id, message_id = (message.get("chat") or {}).get("id"), message.get("message_id")
        req = self.pending.get(nonce)
        if not req or req["user"] != uid or req["expires"] < self.clock():
            self.pending.pop(nonce, None)
            self.tg.answer_callback(cq["id"], "Muddati o'tgan yoki noma'lum so'rov")
            if chat_id and message_id:
                self.tg.edit(chat_id, message_id, "⌛️ So'rov muddati o'tgan. Qaytadan: /restart")
            return
        del self.pending[nonce]
        unit = req["unit"]
        if action != "rs":
            self.tg.answer_callback(cq["id"], "Bekor qilindi")
            self.tg.edit(chat_id, message_id, f"✖️ <code>{esc(unit)}</code>: bekor qilindi.")
            return
        self.tg.answer_callback(cq["id"], "Bajarilmoqda...")
        self.tg.edit(chat_id, message_id, f"⏳ <code>{esc(unit)}</code> qayta ishga tushirilmoqda...")
        log.warning("restart %s requested by %s", unit, uid)
        rc, text = self.run(["systemctl", "restart", unit], 180)
        time.sleep(3)
        _, active = self.run(["systemctl", "is-active", unit], 10)
        ok = rc == 0 and active.strip() == "active"
        result = (f"{'✅' if ok else '❌'} <code>{esc(unit)}</code> qayta ishga tushirildi: "
                  f"holati <b>{esc(active.strip())}</b>")
        if rc != 0:
            result += "\n" + pre(text)
        self.tg.edit(chat_id, message_id, result)
        self.alerts.event(f"🔁 Egasi ({uid}) <code>{esc(unit)}</code> xizmatini qayta ishga "
                          f"tushirdi: {esc(active.strip())}", label="AMAL")

    # ------------------------------------------------------------------ read-only
    def _local(self, ts: float) -> str:
        return datetime.fromtimestamp(ts, self.cfg.tz).strftime("%Y-%m-%d %H:%M")

    def status_text(self) -> str:
        with open("/proc/uptime") as fh:
            uptime = float(fh.read().split()[0])
        with open("/proc/meminfo") as fh:
            mem = checks.parse_meminfo(fh.read())
        st = os.statvfs("/")
        disk = 100.0 * (st.f_blocks - st.f_bfree) / (st.f_blocks - st.f_bfree + st.f_bavail)
        load = os.getloadavg()
        lines = [f"📊 <b>{esc(self.cfg.hostname)}</b> · {self._local(self.clock())} (Toshkent)",
                 f"Ishlash vaqti: {human_duration(uptime)}",
                 f"Yuklama: {load[0]:.2f} / {load[1]:.2f} / {load[2]:.2f} ({os.cpu_count()} CPU)",
                 f"RAM: {mem:.0f}% · Disk /: {disk:.0f}%"]
        if self.alerts.is_muted():
            lines.append(f"🔕 Ogohlantirishlar {self._local(self.alerts.muted_until())} gacha o'chiq")
        last = self.state.data.get("last_cycle")
        if last:
            lines.append(f"Oxirgi tekshiruv: {human_duration(self.clock() - last)} oldin")
        active = list(self.alerts.active().values())
        if not active:
            lines.append("\n✅ Faol muammo yo'q")
        else:
            lines.append(f"\n<b>Faol muammolar ({len(active)}):</b>")
            for a in sorted(active, key=lambda a: (a["severity"] != "critical", a["since"])):
                icon = "🔴" if a["severity"] == "critical" else "🟡"
                lines.append(f"{icon} {a['text']} <i>({human_duration(self.clock() - a['since'])})</i>")
        return "\n".join(lines)

    def disk_text(self) -> str:
        rows = []
        with open("/proc/mounts") as fh:
            for _dev, mnt, fs in checks.parse_mounts(fh.read()):
                st = os.statvfs(mnt)
                used = 100.0 * (st.f_blocks - st.f_bfree) / max(st.f_blocks - st.f_bfree + st.f_bavail, 1)
                inodes = (f"{100.0 * (st.f_files - st.f_ffree) / st.f_files:.0f}%"
                          if st.f_files else "-")
                rows.append(f"{mnt:<10} {used:3.0f}%  {st.f_bavail * st.f_frsize / 1e9:7.1f} GB "
                            f"bo'sh  inode {inodes}")
        text = "💾 <b>Disk</b>\n" + pre("\n".join(rows))
        rc, opts = self.run(["findmnt", "-no", "OPTIONS", self.cfg.quota_mount], 10)
        if "usrquota" not in opts:
            return text + "\n📦 Kvotalar o'chiq."
        rc, report = self.run(["xfs_quota", "-x", "-c", "report -u -b -N", self.cfg.quota_mount], 30)
        users = []
        for r in checks.parse_xfs_quota(report):
            try:
                if r["name"].startswith("#") or pwd.getpwnam(r["name"]).pw_uid < 1000:
                    continue
            except KeyError:
                continue
            limit = r["hard"] or r["soft"]
            users.append((r["used"], f"{r['name']:<16} {r['used'] / 1048576:6.2f} GB / "
                                     + (f"{limit / 1048576:.0f} GB" if limit else "cheksiz")))
        top = "\n".join(line for _, line in sorted(users, reverse=True)[:10]) or "(mijoz yo'q)"
        return text + "\n📦 <b>Mijozlar kvotasi</b> (eng kattalari)\n" + pre(top)

    def services_text(self) -> str:
        units = self.cfg.units
        _, text = self.run(["systemctl", "is-active", *units], 20)
        states = text.split()
        lines = ["⚙️ <b>Xizmatlar</b>"]
        for unit, st in zip(units, states):
            lines.append(f"{'✅' if st == 'active' else '❌'} {esc(unit)}: {esc(st)}")
        rc, dps = self.run(["docker", "ps", "-a", "--filter",
                            f"label=com.docker.compose.project={self.cfg.compose_project}",
                            "--format", "{{json .}}"], 20)
        if rc != 0:
            lines.append(f"\n🐳 Docker javob bermayapti: {esc(dps.strip()[:200])}")
            return "\n".join(lines)
        found = checks.parse_docker_ps(dps)
        expected = self.cfg.expected_containers or sorted(found)
        bad = [n for n in expected if n not in found or found[n]["state"] != "running"
               or "(unhealthy)" in found[n]["status"]]
        lines.append(f"\n🐳 <b>Konteynerlar:</b> {len(expected) - len(bad)}/{len(expected)} ishlayapti")
        for n in bad:
            lines.append(f"❌ {esc(n)}: {esc(found[n]['status'] if n in found else 'yoq')}")
        return "\n".join(lines)

    def top_text(self) -> str:
        _, cpu = self.run(["ps", "-eo", "pid,user:12,pcpu,pmem,etime,comm", "--sort=-pcpu"], 10)
        _, mem = self.run(["ps", "-eo", "pid,user:12,pmem,rss,comm", "--sort=-rss"], 10)
        cpu_lines = "\n".join(cpu.splitlines()[:11])
        mem_lines = "\n".join(mem.splitlines()[:6])
        return "🔥 <b>CPU bo'yicha</b>\n" + pre(cpu_lines) + "\n🧠 <b>RAM bo'yicha</b>\n" + pre(mem_lines)

    def bans_text(self) -> str:
        rc, text = self.run(["fail2ban-client", "status"], 15)
        if rc != 0:
            return f"❌ fail2ban javob bermayapti:\n{pre(text)}"
        jails = []
        for line in text.splitlines():
            if "Jail list:" in line:
                jails = [j.strip() for j in line.split(":", 1)[1].split(",") if j.strip()]
        lines = ["🧱 <b>fail2ban</b>"]
        for jail in jails:
            _, info = self.run(["fail2ban-client", "status", jail], 15)
            count, ips = "0", []
            for line in info.splitlines():
                if "Currently banned:" in line:
                    count = line.split(":", 1)[1].strip()
                if "Banned IP list:" in line:
                    ips = line.split(":", 1)[1].split()
            shown = ", ".join(f"<code>{esc(ip)}</code>" for ip in ips[:15])
            more = f" … +{len(ips) - 15}" if len(ips) > 15 else ""
            lines.append(f"<b>{esc(jail)}</b>: {count}" + (f"\n{shown}{more}" if ips else ""))
        return "\n".join(lines)

    def mailq_text(self) -> str:
        rc, count = self.run(["exim", "-bpc"], 30)
        _, queue = self.run(["exim", "-bp"], 30)
        frozen = queue.count("*** frozen ***")
        domains: dict[str, int] = {}
        for line in queue.splitlines():  # recipient lines are indented by 10 spaces
            if line.startswith("          ") and "@" in line:
                domain = line.strip().split("@")[-1].strip(">")
                domains[domain] = domains.get(domain, 0) + 1
        top = ", ".join(f"{esc(d)} ({n})" for d, n in sorted(domains.items(), key=lambda x: -x[1])[:5])
        first_age = queue.split()[0] if queue.strip() else "-"  # exim -bp lists oldest first
        return (f"📮 <b>Pochta navbati:</b> {esc(count.strip())} ta xat\n"
                f"Muzlatilgan (frozen): {frozen}\nEng eskisi: {esc(first_age)}\n"
                + (f"Eng ko'p qabul qiluvchi domenlar: {top}" if top else ""))

    def backup_text(self) -> str:
        cfg = self.cfg
        latest = checks.latest_backup(cfg.backup_dir) if os.path.isdir(cfg.backup_dir) else None
        lines = ["🗄 <b>Zaxira nusxa</b>"]
        if latest:
            name, ts = latest
            _, size = self.run(["du", "-sh", os.path.join(cfg.backup_dir, name)], 30)
            lines.append(f"Oxirgisi: <code>{esc(name)}</code> ({human_duration(self.clock() - ts)} "
                         f"oldin, {esc(size.split()[0] if size.split() else '?')})")
        else:
            lines.append(f"❌ {esc(cfg.backup_dir)} da zaxira yo'q")
        _, result = self.run(["systemctl", "show", "-p", "Result", "--value", cfg.backup_unit], 10)
        lines.append(f"Oxirgi ishga tushish natijasi: {esc(result.strip() or '?')}")
        timer = cfg.backup_unit.replace(".service", ".timer")
        _, nxt = self.run(["systemctl", "show", "-p", "NextElapseUSecRealtime", "--value", timer], 10)
        if nxt.strip():
            lines.append(f"Keyingisi: {esc(nxt.strip())}")
        return "\n".join(lines)
