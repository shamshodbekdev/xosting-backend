"""Configuration: /etc/xosting-alert/alert.conf (INI) plus BOT_TOKEN from secret.env."""

from __future__ import annotations

import configparser
import os
import zoneinfo
from dataclasses import dataclass, field

CONFIG_DIR = "/etc/xosting-alert"
CONFIG_FILE = os.path.join(CONFIG_DIR, "alert.conf")
SECRET_FILE = os.path.join(CONFIG_DIR, "secret.env")
STATE_DIR = "/var/lib/xosting-alert"
LOG_DIR = "/var/log/xosting-alert"


def _words(value: str) -> list[str]:
    return [w for w in value.replace(",", " ").split() if w]


@dataclass
class Config:
    token: str = ""
    owner_ids: set[int] = field(default_factory=set)
    readonly_ids: set[int] = field(default_factory=set)
    hostname: str = "server"
    healthchecks_url: str = ""
    # thresholds
    disk_warn: float = 80
    disk_crit: float = 90
    inode_warn: float = 80
    inode_crit: float = 90
    mem_warn: float = 90
    mem_crit: float = 95
    load_warn_per_cpu: float = 2.0
    load_crit_per_cpu: float = 4.0
    exim_queue_warn: int = 100
    exim_queue_crit: int = 500
    exim_spike: int = 50
    cert_warn_days: float = 14
    cert_crit_days: float = 10
    expiry_warn_days: float = 14
    expiry_crit_days: float = 3
    backup_max_age_hours: float = 26
    # the last successful offsite (S3) copy may be at most this old
    offsite_max_age_hours: float = 30
    lve_faults_per_hour: int = 100
    quota_warn_pct: float = 90
    # a top-up waiting for staff (HUMO receipt) longer than this is reported
    payment_wait_warn_minutes: float = 60
    # a website chat visitor left without an answer longer than this is reported
    chat_wait_warn_minutes: float = 2
    critical_repeat_minutes: int = 30
    # what to watch
    units: list[str] = field(default_factory=list)
    compose_project: str = "xosting"
    expected_containers: list[str] = field(default_factory=list)
    https_urls: list[str] = field(default_factory=list)
    tls_endpoints: list[str] = field(default_factory=list)
    public_ip: str = ""
    dnsbl_zones: list[str] = field(default_factory=list)
    domains: list[str] = field(default_factory=list)
    backup_dir: str = "/var/backups/xosting"
    backup_unit: str = "xosting-backup.service"
    # offsite copy (deploy/backup/xosting-offsite.sh); empty offsite_env = not watched
    offsite_env: str = "/etc/xosting-offsite/offsite.env"
    offsite_status: str = "/var/lib/xosting-offsite/last-success.json"
    offsite_unit: str = "xosting-offsite.service"
    quota_expected: bool = True
    quota_mount: str = "/"
    sshd_paths: list[str] = field(default_factory=list)
    restart_whitelist: list[str] = field(default_factory=list)
    # where staff approve top-ups (empty = do not watch payments)
    payments_url: str = ""
    # where staff answer the website live chat (empty = do not watch the chat)
    chat_url: str = ""
    summary_time: str = "09:00"
    timezone: str = "Asia/Tashkent"

    @property
    def tz(self):
        return zoneinfo.ZoneInfo(self.timezone)

    @property
    def recipients(self) -> list[int]:
        return sorted(self.owner_ids | self.readonly_ids)

    def is_owner(self, user_id: int) -> bool:
        return user_id in self.owner_ids

    def is_allowed(self, user_id: int) -> bool:
        return user_id in self.owner_ids or user_id in self.readonly_ids


def read_token(path: str = SECRET_FILE) -> str:
    """BOT_TOKEN from the environment (systemd EnvironmentFile) or from secret.env."""
    token = os.environ.get("BOT_TOKEN", "").strip()
    if token:
        return token
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            key, _, value = line.strip().partition("=")
            if key.strip() == "BOT_TOKEN":
                return value.strip().strip("'\"")
    raise RuntimeError(f"BOT_TOKEN not found in {path}")


def load(path: str = CONFIG_FILE, token: str | None = None) -> Config:
    parser = configparser.ConfigParser(interpolation=None)
    if not parser.read(path, encoding="utf-8"):
        raise RuntimeError(f"config file not found: {path}")
    cfg = Config()
    cfg.token = token if token is not None else read_token()

    tg = parser["telegram"]
    cfg.owner_ids = {int(x) for x in _words(tg.get("owner_ids", ""))}
    cfg.readonly_ids = {int(x) for x in _words(tg.get("readonly_ids", ""))} - cfg.owner_ids
    if not cfg.owner_ids:
        raise RuntimeError("telegram.owner_ids is empty")

    general = parser["general"] if parser.has_section("general") else {}
    cfg.hostname = general.get("hostname", "") or os.uname().nodename
    cfg.healthchecks_url = general.get("healthchecks_url", "").strip()
    cfg.critical_repeat_minutes = int(general.get("critical_repeat_minutes", 30))
    cfg.summary_time = general.get("daily_summary_time", "09:00")
    cfg.timezone = general.get("timezone", "Asia/Tashkent")

    if parser.has_section("thresholds"):
        th = parser["thresholds"]
        for name in th:
            if not hasattr(cfg, name):
                raise RuntimeError(f"unknown threshold: {name}")
            current = getattr(cfg, name)
            setattr(cfg, name, type(current)(float(th[name])))  # keeps int fields int

    ch = parser["checks"]
    cfg.units = _words(ch.get("units", ""))
    cfg.compose_project = ch.get("compose_project", "xosting")
    cfg.expected_containers = _words(ch.get("expected_containers", ""))
    cfg.https_urls = _words(ch.get("https_urls", ""))
    cfg.tls_endpoints = _words(ch.get("tls_endpoints", ""))
    cfg.public_ip = ch.get("public_ip", "").strip()
    cfg.dnsbl_zones = _words(ch.get("dnsbl_zones", ""))
    cfg.domains = _words(ch.get("domains", ""))
    cfg.backup_dir = ch.get("backup_dir", cfg.backup_dir)
    cfg.backup_unit = ch.get("backup_unit", cfg.backup_unit)
    cfg.offsite_env = ch.get("offsite_env", cfg.offsite_env).strip()
    cfg.offsite_status = ch.get("offsite_status", cfg.offsite_status)
    cfg.offsite_unit = ch.get("offsite_unit", cfg.offsite_unit)
    cfg.quota_expected = ch.getboolean("quota_expected", True)
    cfg.quota_mount = ch.get("quota_mount", "/")
    cfg.sshd_paths = _words(ch.get("sshd_paths", "/etc/ssh/sshd_config /etc/ssh/sshd_config.d"))
    cfg.restart_whitelist = _words(ch.get("restart_whitelist", ""))
    cfg.payments_url = ch.get("payments_url", "").strip()
    cfg.chat_url = ch.get("chat_url", "").strip()
    return cfg
