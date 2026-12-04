"""Health checks. Every check is ``fn(ctx) -> list[Finding]`` and may call ``ctx.event``.

Checks only use host tools with timeouts (systemctl, journalctl, iptables, exim, docker CLI,
lveinfo, dbctl, xfs_quota, dig, openssl), so they keep working while Docker or MySQL is
down; the check that needs a stopped service reports that instead of failing.
Parsers are separate pure functions so they can be unit-tested.
"""

from __future__ import annotations

import base64
import binascii
import concurrent.futures
import glob
import hashlib
import json
import logging
import os
import pwd
import re
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Callable

from .alerts import Finding, SkipCheck, esc

log = logging.getLogger(__name__)
UA = "xosting-alert/1.0"


class CheckError(Exception):
    pass


def run(cmd: list[str], timeout: float = 30, input_bytes: bytes | None = None) -> tuple[int, str]:
    """Run a command; return (rc, stdout+stderr). Raises CheckError on timeout/missing binary."""
    try:
        proc = subprocess.run(
            cmd, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=timeout, env={**os.environ, "LANG": "C", "LC_ALL": "C", "HOME": "/root"},
        )
    except subprocess.TimeoutExpired:
        raise CheckError(f"{cmd[0]}: {int(timeout)} s ichida javob bermadi") from None
    except FileNotFoundError:
        raise CheckError(f"{cmd[0]}: topilmadi") from None
    return proc.returncode, proc.stdout.decode("utf-8", "replace")


@dataclass
class Context:
    cfg: object
    state: dict                      # this check's own persistent dict
    now: float = field(default_factory=time.time)
    run: Callable = run
    events: list = field(default_factory=list)   # (key, text, icon, label)

    def event(self, text: str, key: str | None = None, critical: bool = False) -> None:
        icon, label = ("🚨", "XAVFSIZLIK") if critical else ("ℹ️", "XABAR")
        self.events.append((key, text, icon, label))


def boot_id() -> str:
    with open("/proc/sys/kernel/random/boot_id") as fh:
        return fh.read().strip()


# =========================================================================== parsers
REAL_FS = {"xfs", "ext4", "ext3", "ext2", "btrfs", "vfat"}


def parse_mounts(text: str) -> list[tuple[str, str, str]]:
    """(device, mountpoint, fstype) of real filesystems, first mount of each device."""
    seen, out = set(), []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[2] not in REAL_FS or not parts[0].startswith("/dev/"):
            continue
        mnt = parts[1].replace("\\040", " ")
        if parts[0] in seen or "/cagefs-skeleton" in mnt or mnt.startswith("/var/cagefs"):
            continue
        seen.add(parts[0])
        out.append((parts[0], mnt, parts[2]))
    return out


def parse_meminfo(text: str) -> float:
    """Used memory in percent (MemTotal - MemAvailable)."""
    values = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        if rest.strip():
            values[key] = int(rest.split()[0])
    total = values["MemTotal"]
    return 100.0 * (total - values["MemAvailable"]) / total


SSH_ACCEPTED = re.compile(r"^Accepted (\S+) for (\S+) from (\S+) port (\d+)")


def parse_ssh_accepted(message: str) -> tuple[str, str, str] | None:
    m = SSH_ACCEPTED.match(message or "")
    return (m.group(2), m.group(3), m.group(1)) if m else None


def parse_uid0(passwd_text: str) -> list[str]:
    users = []
    for line in passwd_text.splitlines():
        parts = line.split(":")
        if len(parts) >= 7 and parts[2] == "0":
            users.append(parts[0])
    return sorted(users)


def key_fingerprints(text: str) -> dict[str, str]:
    """authorized_keys content -> {SHA256 fingerprint: "type comment"}."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        # options may precede the key type: find the base64 blob after a key type
        for i, word in enumerate(parts[:-1]):
            if word.startswith(("ssh-", "ecdsa-", "sk-")):
                try:
                    blob = base64.b64decode(parts[i + 1], validate=True)
                except (binascii.Error, ValueError):
                    break
                fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
                out[fp] = " ".join([word] + parts[i + 2:])[:80]
                break
    return out


def parse_dbctl_restricted(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] == "USER" or len(parts) < 4:
            continue
        rows.append({"user": parts[0], "reason": parts[1], "level": parts[3],
                     "left": parts[4] if len(parts) > 4 else "?"})
    return rows


def parse_xfs_quota(text: str) -> list[dict]:
    """``xfs_quota -x -c 'report -u -b -N'`` -> rows with KiB used/soft/hard."""
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[1].isdigit() and parts[2].isdigit() and parts[3].isdigit():
            rows.append({"name": parts[0], "used": int(parts[1]), "soft": int(parts[2]),
                         "hard": int(parts[3])})
    return rows


def lve_faults(data: dict) -> dict[int, dict[str, int]]:
    """lveinfo JSON -> {lve id: {fault type: count}} for ids with faults."""
    out = {}
    for row in data.get("data", []):
        faults = {k: v for k, v in row.items()
                  if k.endswith(("f", "F")) and isinstance(v, (int, float)) and v > 0}
        if faults:
            out[int(row["ID"])] = {k: int(v) for k, v in faults.items()}
    return out


def parse_licctl_expire(text: str) -> date | None:
    m = re.search(r"^Expire:\s*(\d{4}-\d{2}-\d{2})", text, re.M)
    return date.fromisoformat(m.group(1)) if m else None


def rdap_expiration(data: dict) -> datetime | None:
    for event in data.get("events", []):
        if event.get("eventAction") == "expiration":
            return datetime.fromisoformat(event["eventDate"].replace("Z", "+00:00"))
    return None


def dnsbl_answer(answer: str) -> str:
    """Classify a ``dig +short`` A answer: listed | clean | error."""
    addrs = [a for a in answer.split() if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", a)]
    if not addrs:
        return "clean"
    if any(a.startswith("127.255.255.") or not a.startswith("127.") for a in addrs):
        return "error"  # e.g. Spamhaus refusing queries from public resolvers
    return "listed"


def cert_severity(seconds_left: float, warn_days: float, crit_days: float) -> str | None:
    """Same rule for every certificate (web, panel, mail): critical below ``crit_days``
    (10), warning below ``warn_days`` (14)."""
    if seconds_left < crit_days * 86400:
        return "critical"
    if seconds_left < warn_days * 86400:
        return "warning"
    return None


def parse_docker_ps(text: str) -> dict[str, dict]:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            row = json.loads(line)
            out[row["Names"]] = {"state": row.get("State", ""), "status": row.get("Status", "")}
    return out


def parse_backup_stamp(name: str) -> float | None:
    try:
        return datetime.strptime(name, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


DURATION = re.compile(r"^(\d+)\s*(m|min|daq|h|soat|d|kun)?$")


def parse_duration(text: str) -> int | None:
    """'30m', '2h', '1d', '45' (minutes) -> seconds; None if invalid."""
    m = DURATION.match(text.strip().lower())
    if not m:
        return None
    seconds = {"m": 60, "min": 60, "daq": 60, "h": 3600, "soat": 3600, "d": 86400, "kun": 86400}
    return int(m.group(1)) * seconds[m.group(2) or "m"]


# ============================================================================ checks
def check_system(ctx: Context) -> list[Finding]:
    cfg, out = ctx.cfg, []
    with open("/proc/mounts") as fh:
        mounts = parse_mounts(fh.read())
    for _dev, mnt, _fs in mounts:
        st = os.statvfs(mnt)
        if st.f_blocks:
            used = 100.0 * (st.f_blocks - st.f_bfree) / (st.f_blocks - st.f_bfree + st.f_bavail)
            free_gb = st.f_bavail * st.f_frsize / 1e9
            for limit, sev in ((cfg.disk_crit, "critical"), (cfg.disk_warn, "warning")):
                if used >= limit:
                    out.append(Finding(f"disk:{mnt}", sev,
                                       f"💾 Disk to'lmoqda: <code>{esc(mnt)}</code> {used:.0f}% "
                                       f"band (bo'sh {free_gb:.1f} GB)"))
                    break
        if st.f_files:
            iused = 100.0 * (st.f_files - st.f_ffree) / st.f_files
            for limit, sev in ((cfg.inode_crit, "critical"), (cfg.inode_warn, "warning")):
                if iused >= limit:
                    out.append(Finding(f"inode:{mnt}", sev,
                                       f"📁 Inode tugamoqda: <code>{esc(mnt)}</code> {iused:.0f}%"))
                    break
    with open("/proc/meminfo") as fh:
        mem = parse_meminfo(fh.read())
    for limit, sev in ((cfg.mem_crit, "critical"), (cfg.mem_warn, "warning")):
        if mem >= limit:
            out.append(Finding("mem", sev, f"🧠 Operativ xotira {mem:.0f}% band", need=3))
            break
    load5 = os.getloadavg()[1]
    cpus = os.cpu_count() or 1
    for limit, sev in ((cfg.load_crit_per_cpu, "critical"), (cfg.load_warn_per_cpu, "warning")):
        if load5 >= limit * cpus:
            out.append(Finding("load", sev,
                               f"⚙️ Yuklama yuqori: {load5:.1f} (5 daq o'rtacha, {cpus} CPU)",
                               need=3))
            break
    return out


def check_quota(ctx: Context) -> list[Finding]:
    cfg, out = ctx.cfg, []
    _, opts = ctx.run(["findmnt", "-no", "OPTIONS", cfg.quota_mount], 10)
    enabled = "usrquota" in opts or "uquota" in opts
    if cfg.quota_expected and not enabled:
        out.append(Finding("off", "critical",
                           f"📦 Disk kvotalari o'chiq: <code>{esc(cfg.quota_mount)}</code> "
                           "kvotasiz ulangan, tariflar disk limiti ishlamayapti "
                           "(deploy/README.md → Disk quotas)"))
    if enabled and cfg.quota_mount == "/":
        rc, info = ctx.run(["grubby", "--info=DEFAULT"], 15)
        if rc == 0 and "usrquota" not in info and "uquota" not in info:
            out.append(Finding("not-permanent", "warning",
                               "📦 Kvotalar hozir yoqilgan, lekin doimiy emas: standart yuklash "
                               "yozuvida <code>rootflags=usrquota,grpquota</code> yo'q, keyingi "
                               "qayta yuklashda kvotalar o'chadi (deploy/README.md → "
                               "\"Make it permanent\")"))
    if enabled:
        rc, text = ctx.run(["xfs_quota", "-x", "-c", "report -u -b -N", cfg.quota_mount], 30)
        if rc != 0:
            raise CheckError(f"xfs_quota: {text.strip()[:200]}")
        for row in parse_xfs_quota(text):
            limit = row["hard"] or row["soft"]
            if not limit or row["name"] == "root":
                continue
            pct = 100.0 * row["used"] / limit
            if pct >= cfg.quota_warn_pct:
                out.append(Finding(f"user:{row['name']}", "warning",
                                   f"📦 Mijoz kvotaga yaqin: <code>{esc(row['name'])}</code> "
                                   f"{pct:.0f}% ({row['used'] / 1048576:.1f} / "
                                   f"{limit / 1048576:.1f} GB)"))
    return out


def check_units(ctx: Context) -> list[Finding]:
    units = ctx.cfg.units
    _, text = ctx.run(["systemctl", "is-active", *units], 20)
    states = text.split()
    if len(states) != len(units):
        raise CheckError(f"systemctl is-active: kutilmagan javob: {text.strip()[:200]}")
    return [Finding(unit, "critical", f"🛑 Xizmat ishlamayapti: <code>{esc(unit)}</code> ({esc(st)})",
                    need=2)
            for unit, st in zip(units, states) if st != "active"]


def check_containers(ctx: Context) -> list[Finding]:
    cfg = ctx.cfg
    rc, st = ctx.run(["systemctl", "is-active", "docker"], 10)
    if st.strip() != "active":
        raise SkipCheck("docker is not running (reported by the units check)")
    rc, text = ctx.run(["docker", "ps", "-a", "--no-trunc", "--filter",
                        f"label=com.docker.compose.project={cfg.compose_project}",
                        "--format", "{{json .}}"], 30)
    if rc != 0:
        return [Finding("docker-api", "critical",
                        f"🐳 Docker javob bermayapti: {esc(text.strip()[:200])}", need=2)]
    found = parse_docker_ps(text)
    out = []
    for name in cfg.expected_containers or sorted(found):
        c = found.get(name)
        if c is None:
            out.append(Finding(name, "critical", f"🐳 Konteyner yo'q: <code>{esc(name)}</code>",
                               need=2))
        elif c["state"] != "running":
            out.append(Finding(name, "critical",
                               f"🐳 Konteyner ishlamayapti: <code>{esc(name)}</code> "
                               f"({esc(c['status'])})", need=2))
        elif "(unhealthy)" in c["status"]:
            out.append(Finding(name, "critical",
                               f"🐳 Konteyner nosog'lom: <code>{esc(name)}</code> "
                               f"({esc(c['status'])})", need=2))
    return out


def http_probe(url: str, timeout: float = 15) -> str | None:
    """None if the site answers (any status below 500), else the problem.

    423 Locked counts as down: ISPmanager answers it when the panel is stuck locked
    (seen 2026-12-03 after a stale /usr/local/mgr5/tmp/ispmgr.lock), and nobody can log in."""
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=ssl.create_default_context()):
            return None
    except urllib.error.HTTPError as exc:
        return None if exc.code < 500 and exc.code != 423 else f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return str(getattr(exc, "reason", exc))[:200]
    except Exception as exc:  # timeouts, resets
        return f"{type(exc).__name__}: {exc}"[:200]


def check_https(ctx: Context) -> list[Finding]:
    urls = ctx.cfg.https_urls
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(urls) or 1) as pool:
        results = dict(zip(urls, pool.map(http_probe, urls)))
    return [Finding(url, "critical", f"🌐 Sayt ochilmayapti: {esc(url)}\n<i>{esc(err)}</i>", need=2)
            for url, err in results.items() if err]


def _tls_socket(host: str, port: int, mode: str, context: ssl.SSLContext, timeout: float = 15):
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        if mode == "smtp":
            f = sock.makefile("rb")
            def reply():
                while True:
                    line = f.readline()
                    if not line or line[3:4] != b"-":
                        return line
            reply()
            sock.sendall(b"EHLO xosting-alert\r\n")
            reply()
            sock.sendall(b"STARTTLS\r\n")
            if not reply().startswith(b"220"):
                raise ssl.SSLError("STARTTLS rejected")
        server_name = None if re.fullmatch(r"[\d.]+", host) and not context.check_hostname else host
        return context.wrap_socket(sock, server_hostname=server_name)
    except Exception:
        sock.close()
        raise


def tls_probe(endpoint: str, run_cmd: Callable = run) -> dict:
    """endpoint 'host:port[:smtp]' -> {not_before, not_after, verify_error}."""
    host, port, *mode = endpoint.split(":")
    mode = mode[0] if mode else "tls"
    insecure = ssl.create_default_context()
    insecure.check_hostname = False
    insecure.verify_mode = ssl.CERT_NONE
    with _tls_socket(host, int(port), mode, insecure) as tls:
        der = tls.getpeercert(binary_form=True)
    rc, text = run_cmd(["openssl", "x509", "-inform", "DER", "-noout", "-startdate", "-enddate"],
                       10, der)
    dates = dict(line.split("=", 1) for line in text.strip().splitlines() if "=" in line)
    result = {"not_before": ssl.cert_time_to_seconds(dates["notBefore"]),
              "not_after": ssl.cert_time_to_seconds(dates["notAfter"]), "verify_error": None}
    try:
        with _tls_socket(host, int(port), mode, ssl.create_default_context()):
            pass
    except ssl.SSLCertVerificationError as exc:
        result["verify_error"] = exc.verify_message or str(exc)
    return result


def check_tls(ctx: Context) -> list[Finding]:
    cfg, out = ctx.cfg, []
    for ep in cfg.tls_endpoints:
        try:
            r = tls_probe(ep, ctx.run)
        except Exception as exc:
            out.append(Finding(ep, "critical", f"🔐 TLS ulanib bo'lmadi: <code>{esc(ep)}</code>\n"
                                               f"<i>{esc(str(exc)[:200])}</i>", need=2))
            continue
        left = r["not_after"] - ctx.now
        expires = datetime.fromtimestamp(r["not_after"], timezone.utc).strftime("%Y-%m-%d")
        sev = cert_severity(left, cfg.cert_warn_days, cfg.cert_crit_days)
        if sev:
            what = "muddati tugagan" if left <= 0 else f"{left / 86400:.1f} kunda tugaydi"
            out.append(Finding(f"{ep}:expiry", sev, f"🔐 SSL sertifikat {what}: "
                                                    f"<code>{esc(ep)}</code> ({expires})"))
        if r["verify_error"]:
            out.append(Finding(f"{ep}:trust", "warning",
                               f"🔐 SSL sertifikat ishonchsiz: <code>{esc(ep)}</code> "
                               f"({esc(r['verify_error'])})"))
    return out


def check_ssh_logins(ctx: Context) -> list[Finding]:
    st = ctx.state
    last_us = int(st.get("last_us") or ctx.now * 1e6)
    rc, text = ctx.run(["journalctl", "-u", "sshd.service", "-o", "json", "--no-pager",
                        "--since", f"@{last_us // 1_000_000}"], 30)
    newest = last_us
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        entry = json.loads(line)
        ts = int(entry.get("__REALTIME_TIMESTAMP", 0))
        if ts <= last_us:
            continue
        newest = max(newest, ts)
        hit = parse_ssh_accepted(entry.get("MESSAGE") if isinstance(entry.get("MESSAGE"), str)
                                 else "")
        if hit:
            user, ip, method = hit
            when = datetime.fromtimestamp(ts / 1e6, ctx.cfg.tz).strftime("%Y-%m-%d %H:%M:%S")
            ctx.event(f"🔑 <b>SSH orqali kirish</b>\nFoydalanuvchi: <code>{esc(user)}</code>\n"
                      f"IP: <code>{esc(ip)}</code>\nUsul: {esc(method)}\nVaqt: {when}")
            st["count_today"] = st.get("count_today", 0) + 1
    st["last_us"] = newest
    return []


def _watched_key_files() -> list[str]:
    homes = {"/root"}
    wheel = set()
    try:
        import grp
        wheel = set(grp.getgrnam("wheel").gr_mem)
    except KeyError:
        pass
    for p in pwd.getpwall():
        if p.pw_uid == 0 or p.pw_name in wheel:
            homes.add(p.pw_dir)
    return sorted(f"{h}/.ssh/{n}" for h in homes for n in ("authorized_keys", "authorized_keys2"))


def _expand(paths: list[str]) -> list[str]:
    files = []
    for p in paths:
        files.extend(sorted(glob.glob(os.path.join(p, "*"))) if os.path.isdir(p) else [p])
    return files


def check_security(ctx: Context) -> list[Finding]:
    st, first = ctx.state, "uid0" not in ctx.state
    with open("/etc/passwd") as fh:
        uid0 = parse_uid0(fh.read())
    if not first:
        for name in sorted(set(uid0) - set(st["uid0"])):
            ctx.event(f"👤 <b>Yangi UID 0 (root huquqli) foydalanuvchi:</b> <code>{esc(name)}</code>\n"
                      "Agar buni siz qo'shmagan bo'lsangiz, server buzilgan bo'lishi mumkin. "
                      "(ISPmanager administrator qo'shganda ham shunday bo'ladi.)",
                      critical=True)
        for name in sorted(set(st["uid0"]) - set(uid0)):
            ctx.event(f"👤 UID 0 foydalanuvchi o'chirildi: <code>{esc(name)}</code>")
    st["uid0"] = uid0

    keys = st.setdefault("keys", {})
    for path in _watched_key_files():
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                current = key_fingerprints(fh.read())
        except FileNotFoundError:
            current = None
        before = keys.get(path, "absent") if not first else "skip"
        if before != "skip" and before != (current if current is not None else "absent"):
            old = before if isinstance(before, dict) else {}
            new = current or {}
            lines = [f"➕ {esc(new[fp])} <code>{fp}</code>" for fp in sorted(set(new) - set(old))]
            lines += [f"➖ {esc(old[fp])} <code>{fp}</code>" for fp in sorted(set(old) - set(new))]
            state = "yaratildi" if before == "absent" else "o'chirildi" if current is None \
                else "o'zgardi"
            ctx.event(f"🗝 <b>authorized_keys {state}:</b> <code>{esc(path)}</code>\n"
                      + ("\n".join(lines) or "(kalitlar o'zgarmadi, faqat fayl)"), critical=True)
        keys[path] = current if current is not None else "absent"

    hashes = st.setdefault("sshd", {})
    current_files = {}
    for path in _expand(ctx.cfg.sshd_paths):
        try:
            with open(path, "rb") as fh:
                current_files[path] = hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            continue
    if not first and current_files != hashes:
        changed = sorted(p for p in set(current_files) | set(hashes)
                         if current_files.get(p) != hashes.get(p))
        rc, test = ctx.run(["sshd", "-t"], 15)
        verdict = "✅ <code>sshd -t</code>: xatosiz" if rc == 0 else \
            f"❌ <code>sshd -t</code> XATO (sshd qayta ishga tushsa SSH ishlamaydi!):\n" \
            f"<code>{esc(test.strip()[:300])}</code>"
        ctx.event("🛡 <b>SSH server sozlamasi o'zgardi:</b>\n"
                  + "\n".join(f"<code>{esc(p)}</code>" for p in changed) + f"\n{verdict}",
                  critical=True)
    st["sshd"] = current_files
    return []


MALWARE_REPORT = "/var/lib/xosting-malware/report.json"


def malware_news(report: dict, seen: list[str]) -> list[dict]:
    """Infected files of ``report`` not reported before (``seen``: "path|signature")."""
    known = set(seen)
    return [f for f in report.get("infected") or []
            if f"{f.get('path')}|{f.get('signature')}" not in known]


def check_malware(ctx: Context) -> list[Finding]:
    """ClamAV report of hosting accounts (deploy/security/xosting-malware-scan)."""
    try:
        with open(MALWARE_REPORT, encoding="utf-8") as fh:
            report = json.load(fh)
    except (OSError, ValueError):
        return []
    st = ctx.state.setdefault("malware", {"scanned_at": 0, "seen": []})
    if report.get("scanned_at", 0) <= st["scanned_at"]:
        return []
    st["scanned_at"] = report.get("scanned_at", 0)
    new = malware_news(report, st["seen"])
    st["seen"] = [f"{f.get('path')}|{f.get('signature')}" for f in report.get("infected") or []]
    if new:
        lines = [f"• <code>{esc(f.get('account', '?'))}</code> {esc(f.get('signature', ''))}\n"
                 f"  <code>{esc(f.get('path', ''))}</code>" for f in new[:10]]
        more = f"\n… va yana {len(new) - 10} ta" if len(new) > 10 else ""
        ctx.event(f"🦠 <b>Zararli fayl topildi ({len(new)} ta)</b>\n" + "\n".join(lines) + more
                  + "\n\nFayllar o'chirilmadi. Tekshirib, mijoz bilan bog'laning.", critical=True)
    return []


def check_fail2ban(ctx: Context) -> list[Finding]:
    st = ctx.state
    rc, _ = ctx.run(["iptables", "-w", "5", "-n", "-L", "f2b-sshd"], 15)
    if rc == 0:
        return []
    if ctx.now - st.get("last_restart", 0) < 600:
        return [Finding("chain", "critical",
                        "🧱 <code>f2b-sshd</code> iptables zanjiri yo'q: SSH hujumlari "
                        "bloklanmayapti (fail2ban yaqinda qayta ishga tushirilgan, kutilmoqda)")]
    st["last_restart"] = ctx.now
    rc, text = ctx.run(["systemctl", "restart", "fail2ban"], 90)
    restored = False
    for _ in range(15):
        time.sleep(2)
        if ctx.run(["iptables", "-w", "5", "-n", "-L", "f2b-sshd"], 15)[0] == 0:
            restored = True
            break
    if restored:
        ctx.event("🧱 <code>f2b-sshd</code> iptables zanjiri yo'qolgan edi. fail2ban avtomatik "
                  "qayta ishga tushirildi, zanjir tiklandi ✅")
        return []
    ctx.event("🧱 <code>f2b-sshd</code> zanjiri yo'q. fail2ban qayta ishga tushirildi, lekin "
              f"zanjir tiklanmadi ❌\n<code>{esc(text.strip()[:300])}</code>", critical=True)
    return [Finding("chain", "critical",
                    "🧱 <code>f2b-sshd</code> iptables zanjiri yo'q: SSH hujumlari bloklanmayapti")]


def check_exim(ctx: Context) -> list[Finding]:
    cfg, st = ctx.cfg, ctx.state
    rc, text = ctx.run(["exim", "-bpc"], 30)
    if rc != 0 or not text.strip().isdigit():
        raise CheckError(f"exim -bpc: {text.strip()[:200]}")
    count = int(text.strip())
    history = [h for h in st.get("history", []) if ctx.now - h[0] <= 600]
    history.append([ctx.now, count])
    st["history"] = history
    out = []
    for limit, sev in ((cfg.exim_queue_crit, "critical"), (cfg.exim_queue_warn, "warning")):
        if count >= limit:
            out.append(Finding("size", sev, f"📮 Pochta navbatida {count} ta xat (chegara {limit}). "
                                            "Spam yuborilayotgan bo'lishi mumkin: /mailq",
                               need=2))
            break
    growth = count - min(c for _, c in history)
    if growth >= cfg.exim_spike:
        out.append(Finding("spike", "warning",
                           f"📮 Pochta navbati keskin o'sdi: 10 daqiqada +{growth} "
                           f"(hozir {count}). /mailq"))
    return out


def check_dnsbl(ctx: Context) -> list[Finding]:
    cfg = ctx.cfg
    rev = ".".join(reversed(cfg.public_ip.split(".")))

    def lookup(zone: str):
        test = ctx.run(["dig", "+short", "+time=3", "+tries=1", f"2.0.0.127.{zone}", "A"], 10)[1]
        if dnsbl_answer(test) != "listed":
            return zone, "unusable"
        return zone, dnsbl_answer(ctx.run(["dig", "+short", "+time=3", "+tries=1",
                                           f"{rev}.{zone}", "A"], 10)[1])

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = dict(pool.map(lookup, cfg.dnsbl_zones))
    ctx.state["last"] = results
    return [Finding(zone, "warning",
                    f"⛔️ Server IP <code>{esc(cfg.public_ip)}</code> qora ro'yxatda: "
                    f"<code>{esc(zone)}</code> (xatlar spamga tushishi mumkin)")
            for zone, verdict in results.items() if verdict == "listed"]


def check_lve(ctx: Context) -> list[Finding]:
    rc, text = ctx.run(["lveinfo", "--period=1h", "-j", "-l", "1000"], 60)
    if rc != 0:
        raise CheckError(f"lveinfo: {text.strip()[:200]}")
    out = []
    for lve_id, faults in lve_faults(json.loads(text)).items():
        total = sum(faults.values())
        if lve_id < 1000 or total < ctx.cfg.lve_faults_per_hour:
            continue
        try:
            name = pwd.getpwuid(lve_id).pw_name
        except KeyError:
            name = str(lve_id)
        detail = ", ".join(f"{k}={v}" for k, v in sorted(faults.items()))
        out.append(Finding(name, "warning",
                           f"📉 Mijoz LVE limitlariga doimiy urilmoqda: <code>{esc(name)}</code> "
                           f"(oxirgi 1 soatda {total} ta: {esc(detail)})", need=3))
    return out


def check_governor(ctx: Context) -> list[Finding]:
    rc, text = ctx.run(["dbctl", "list-restricted"], 20)
    if rc != 0:
        raise CheckError(f"dbctl: {text.strip()[:200]}")
    return [Finding(r["user"], "warning",
                    f"🐢 MySQL Governor cheklovi: <code>{esc(r['user'])}</code> "
                    f"(sabab {esc(r['reason'])}, daraja {esc(r['level'])})", need=2)
            for r in parse_dbctl_restricted(text)]


def latest_backup(backup_dir: str) -> tuple[str, float] | None:
    best = None
    for name in os.listdir(backup_dir):
        path = os.path.join(backup_dir, name)
        if not os.path.isdir(path):
            continue
        ts = parse_backup_stamp(name) or os.path.getmtime(path)
        if best is None or ts > best[1]:
            best = (name, ts)
    return best


def check_backup(ctx: Context) -> list[Finding]:
    cfg, out = ctx.cfg, []
    latest = latest_backup(cfg.backup_dir) if os.path.isdir(cfg.backup_dir) else None
    if latest is None:
        out.append(Finding("missing", "critical",
                           f"🗄 Zaxira nusxa topilmadi: <code>{esc(cfg.backup_dir)}</code>"))
    else:
        age_h = (ctx.now - latest[1]) / 3600
        if age_h > cfg.backup_max_age_hours:
            out.append(Finding("age", "critical",
                               f"🗄 Oxirgi zaxira nusxa {age_h:.0f} soat oldin olingan "
                               f"(<code>{esc(latest[0])}</code>, chegara "
                               f"{cfg.backup_max_age_hours:.0f} soat)"))
    _, result = ctx.run(["systemctl", "show", "-p", "Result", "--value", cfg.backup_unit], 10)
    if result.strip() not in ("success", ""):
        out.append(Finding("failed", "critical",
                           f"🗄 Oxirgi zaxiralash muvaffaqiyatsiz: <code>{esc(cfg.backup_unit)}"
                           f"</code> ({esc(result.strip())}). "
                           f"<code>journalctl -u {esc(cfg.backup_unit)}</code>"))
    return out


def _env_value(path: str, key: str) -> str:
    """One value from a KEY=value file (the rest, secrets included, is never kept)."""
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            name, sep, value = line.strip().partition("=")
            if sep and name.strip() == key:
                return value.strip().strip("'\"")
    return ""


def check_offsite(ctx: Context) -> list[Finding]:
    """Backups copied off the server (S3): configured, recent and not failing."""
    cfg = ctx.cfg
    if not cfg.offsite_env:
        raise SkipCheck("offsite_env is not set")
    try:
        configured = bool(_env_value(cfg.offsite_env, "S3_BUCKET"))
    except FileNotFoundError:
        configured = False
    if not configured:
        return [Finding("offsite-unconfigured", "warning",
                        "☁️ Zaxira nusxalar hali serverdan tashqariga ko'chirilmayapti: "
                        f"<code>{esc(cfg.offsite_env)}</code> faylida S3 sozlamalari bo'sh. "
                        "Disk ishdan chiqsa, nusxalar ham yo'qoladi.")]
    out = []
    try:
        with open(cfg.offsite_status, encoding="utf-8") as fh:
            finished = float(json.load(fh)["finished"])
    except (OSError, ValueError, KeyError):
        finished = None
    if finished is None:
        out.append(Finding("offsite-age", "critical",
                           "☁️ Zaxira nusxalar hali bir marta ham S3 ga ko'chirilmagan. "
                           f"<code>journalctl -u {esc(cfg.offsite_unit)}</code>", need=2))
    elif (age_h := (ctx.now - finished) / 3600) > cfg.offsite_max_age_hours:
        out.append(Finding("offsite-age", "critical",
                           f"☁️ Oxirgi muvaffaqiyatli S3 nusxasi {age_h:.0f} soat oldin "
                           f"(chegara {cfg.offsite_max_age_hours:.0f} soat). "
                           f"<code>journalctl -u {esc(cfg.offsite_unit)}</code>"))
    _, result = ctx.run(["systemctl", "show", "-p", "Result", "--value", cfg.offsite_unit], 10)
    if result.strip() not in ("success", ""):
        out.append(Finding("offsite-failed", "critical",
                           f"☁️ Zaxirani S3 ga ko'chirish xato bilan tugadi ({esc(result.strip())}). "
                           f"<code>journalctl -u {esc(cfg.offsite_unit)}</code>"))
    return out


def _expiry_finding(key: str, what: str, expires: datetime, ctx: Context) -> Finding | None:
    days = (expires.timestamp() - ctx.now) / 86400
    if days > ctx.cfg.expiry_warn_days:
        return None
    sev = "critical" if days <= ctx.cfg.expiry_crit_days else "warning"
    when = "muddati tugagan" if days <= 0 else f"{days:.0f} kunda tugaydi"
    return Finding(key, sev, f"📅 {what} {when} ({expires:%Y-%m-%d})")


def check_licenses(ctx: Context) -> list[Finding]:
    out = []
    rc, text = ctx.run(["/usr/local/mgr5/sbin/licctl", "info", "ispmgr"], 60)
    expires = parse_licctl_expire(text)
    if expires is None:
        out.append(Finding("ispmanager-unknown", "warning",
                           "📅 ISPmanager litsenziya muddatini o'qib bo'lmadi "
                           "(<code>licctl info ispmgr</code>)"))
    else:
        f = _expiry_finding("ispmanager", "ISPmanager litsenziyasi",
                            datetime.combine(expires, datetime.min.time(), timezone.utc), ctx)
        if f:
            out.append(f)
    rc, text = ctx.run(["cldetect", "--check-license"], 60)
    if text.strip() != "OK":
        out.append(Finding("cloudlinux", "critical",
                           f"📅 CloudLinux litsenziyasi yaroqsiz: {esc(text.strip()[:200])}"))
    try:
        with open("/etc/sysconfig/rhn/jwt.token") as fh:
            payload = fh.read().strip().split(".")[1]
        exp = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"]
        if exp < ctx.now - 3600:
            out.append(Finding("cloudlinux-token", "warning",
                               "📅 CloudLinux litsenziya tokeni yangilanmayapti (muddati "
                               f"{datetime.fromtimestamp(exp, timezone.utc):%Y-%m-%d %H:%M} UTC da "
                               "tugagan). <code>rhn_check</code> ni tekshiring"))
    except (OSError, IndexError, KeyError, ValueError):
        pass
    return out


def check_domains(ctx: Context) -> list[Finding]:
    out = []
    for domain in ctx.cfg.domains:
        req = urllib.request.Request(f"https://rdap.org/domain/{domain}",
                                     headers={"User-Agent": UA, "Accept": "application/rdap+json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            expires = rdap_expiration(json.loads(resp.read().decode()))
        if expires is None:
            raise CheckError(f"RDAP: {domain} uchun muddat yo'q")
        ctx.state[domain] = expires.isoformat()
        f = _expiry_finding(domain, f"Domen <code>{esc(domain)}</code>", expires, ctx)
        if f:
            out.append(f)
    return out


# name -> (function, interval seconds)
# ------------------------------------------------------------------ payments ---

PAYMENTS_SQL = """
select json_build_object(
  'waiting', (select coalesce(json_agg(json_build_object(
      'n', number, 'a', amount, 'm', method, 't', extract(epoch from created_at))), '[]')
    from billing_deposit where status = 'pending' and channel = 'manual'),
  'checkout_failed', (select count(*) from billing_deposit where channel = 'online'
      and reject_reason = 'The payment could not be started.'
      and reviewed_at > now() - interval '15 minutes'),
  'humo_auto', (select coalesce(bool_or(is_enabled), false) from billing_humoautopaysettings)
)
"""


def check_payments(ctx: Context) -> list[Finding]:
    """Payment health: receipts waiting too long, CHECKOUT.UZ refusing payments, the HUMO
    listener down while HUMO Auto Pay is on.

    Per-item business messages (each new receipt, expired HUMO deposits, transfers the
    bot could not match) are sent by billing-service through @Xosting_Notice_bot.
    """
    cfg = ctx.cfg
    if not cfg.payments_url:
        raise SkipCheck("payments_url is not set")
    postgres = f"{cfg.compose_project}-postgres-1"
    rc, text = ctx.run(["docker", "exec", postgres, "psql", "-U", "postgres", "-d", "billing_db",
                        "-AtX", "-c", PAYMENTS_SQL], 30)
    if rc != 0:
        raise SkipCheck(f"billing_db unreachable: {text.strip()[:200]}")
    data = json.loads(text.strip().splitlines()[-1])
    url = esc(cfg.payments_url)
    ctx.state.pop("seen", None)  # left over from the per-item messages

    out = []
    old = [d for d in data["waiting"] if ctx.now - d["t"] > cfg.payment_wait_warn_minutes * 60]
    if old:
        out.append(Finding("payments-waiting", "warning",
                           f"⏳ {len(old)} ta to'lov arizasi {int(cfg.payment_wait_warn_minutes)} "
                           f"daqiqadan ortiq tasdiq kutyapti: {url}"))
    if data["checkout_failed"]:
        out.append(Finding("checkout-failing", "critical",
                           f"💥 CHECKOUT.UZ to'lovni ochmayapti: oxirgi 15 daqiqada "
                           f"{data['checkout_failed']} ta urinish xato bilan tugadi. Kassa API kalitini "
                           f"(Django admin → Payment providers → CHECKOUT.UZ) va Checkout.uz "
                           f"kabinetidagi IP whitelist'ni tekshiring; aniq sabab: "
                           f"<code>deploy/xostingctl logs billing-service</code>."))
    if data["humo_auto"]:
        name = f"{cfg.compose_project}-billing-humo-listener-1"
        rc, st = ctx.run(["docker", "inspect", "-f", "{{.State.Status}}", name], 15)
        if rc != 0 or st.strip() != "running":
            out.append(Finding("humo-listener", "critical",
                               f"🤖 HUMO tinglovchi ishlamayapti (<code>{esc(name)}</code>: "
                               f"{esc(st.strip()[:80] or 'topilmadi')}). HUMO to'lovlar "
                               f"avtomatik tasdiqlanmaydi.", need=2))
    return out


CHAT_SQL = """
select coalesce(json_agg(json_build_object(
    'n', s.visitor_name, 'p', s.visitor_phone, 't', extract(epoch from w.since))), '[]')
from chat_sessions s
cross join lateral (
  select min(m.created_at) as since from chat_messages m
  where m.session_id = s.id and m.author = 'visitor'
    and m.created_at > coalesce((select max(x.created_at) from chat_messages x
                                 where x.session_id = s.id and x.author = 'staff'), '-infinity')
) w
where s.status = 'open' and w.since is not null
"""


def check_chat(ctx: Context) -> list[Finding]:
    """Website live chat: visitors waiting for an operator's answer.

    One alert per waiting spell: it fires once and clears when every waiting visitor
    has an answer (or the chat is closed).
    """
    cfg = ctx.cfg
    if not cfg.chat_url:
        raise SkipCheck("chat_url is not set")
    postgres = f"{cfg.compose_project}-postgres-1"
    rc, text = ctx.run(["docker", "exec", postgres, "psql", "-U", "postgres", "-d", "support_db",
                        "-AtX", "-c", CHAT_SQL], 30)
    if rc != 0:
        raise SkipCheck(f"support_db unreachable: {text.strip()[:200]}")
    waiting = json.loads(text.strip().splitlines()[-1])
    late = sorted((w for w in waiting if ctx.now - w["t"] > cfg.chat_wait_warn_minutes * 60),
                  key=lambda w: w["t"])
    if not late:
        return []
    who = ", ".join(f"{esc(w['n'])} ({esc(w['p'])}, {int((ctx.now - w['t']) // 60)} daq.)"
                    for w in late[:5])
    more = f" va yana {len(late) - 5} ta" if len(late) > 5 else ""
    return [Finding("chat-waiting", "warning",
                    f"💬 Onlayn chatda {len(late)} ta mijoz javob kutyapti: {who}{more}. "
                    f"Javob berish: {esc(cfg.chat_url)}")]


CHECKS: dict[str, tuple[Callable[[Context], list[Finding]], int]] = {
    "system": (check_system, 60),
    "units": (check_units, 60),
    "containers": (check_containers, 60),
    "https": (check_https, 60),
    "ssh": (check_ssh_logins, 60),
    "security": (check_security, 60),
    "fail2ban": (check_fail2ban, 60),
    "malware": (check_malware, 300),
    "exim": (check_exim, 60),
    "governor": (check_governor, 60),
    "payments": (check_payments, 60),
    "chat": (check_chat, 60),
    "quota": (check_quota, 300),
    "lve": (check_lve, 300),
    "backup": (check_backup, 300),
    "offsite": (check_offsite, 300),
    "tls": (check_tls, 3600),
    "dnsbl": (check_dnsbl, 3600),
    "licenses": (check_licenses, 21600),
    "domains": (check_domains, 21600),
}
