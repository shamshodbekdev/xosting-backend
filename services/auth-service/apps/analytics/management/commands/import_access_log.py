"""Rebuild page views before the beacon from nginx access logs.

The platform's nginx log has no host column, but a browser asks for a page's scripts,
styles and images with ``Referer: <page url>``: every such request names the site and
the page it was loaded for. A page view is one (browser, page url) pair within 30
minutes; requests without our own Referer (crawlers, the HTML itself) are not counted.

Only real browsers are counted: a browser that renders a page fetches several static
files (scripts, styles, images, icons) within seconds. Scanners with forged browser user
agents follow a redirect or fetch a single file, so an address + user agent that never
loaded REAL_BURST static files within REAL_WINDOW is dropped, as are bot user agents.
Headless renderers (search engine and preview crawlers with forged phone user agents)
load whole pages but never ask for the site icon, which every real browser does.

    python manage.py import_access_log /logs/access.log [--until ISO] [--exclude-ip IP] [--dry-run]

Idempotent: previously imported rows (source=log) are replaced. Only views before
``--until`` (default: the first beacon view) are imported, so nothing is counted twice.
"""

import gzip
import hashlib
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.analytics import useragent
from apps.analytics.models import PageView

LINE = re.compile(
    r'^(?P<ip>\S+) \S+ \S+ \[(?P<time>[^\]]+)\] "(?P<method>\S+) (?P<path>\S+)[^"]*" '
    r'(?P<status>\d{3}) \S+ "(?P<referer>[^"]*)" "(?P<ua>[^"]*)"'
)
SITES = {
    "xosting.net": "landing",
    "www.xosting.net": "landing",
    "auth.xosting.net": "auth",
    "my.xosting.net": "my",
}
SAME_VIEW = timedelta(minutes=30)
SESSION_GAP = timedelta(minutes=30)
REAL_BURST = 3
REAL_WINDOW = timedelta(seconds=10)
ICON = re.compile(r"^/(favicon|apple-touch-icon|site\.webmanifest)")
STATIC = re.compile(
    r"^/(_next/(static|image)|favicon|apple-touch|site\.webmanifest)|\.(js|css|png|jpe?g|svg|webp|ico|woff2?)(\?|$)"
)


def real_browser(statics: list[datetime]) -> bool:
    """Did this browser load REAL_BURST static files within REAL_WINDOW at least once?"""
    statics.sort()
    return any(
        statics[i + REAL_BURST - 1] - statics[i] <= REAL_WINDOW
        for i in range(len(statics) - REAL_BURST + 1)
    )


class Command(BaseCommand):
    help = "Import page views from nginx access logs (before the beacon started)."

    def add_arguments(self, parser):
        parser.add_argument("paths", nargs="+")
        parser.add_argument("--until", help="ISO time; default: first beacon view")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument(
            "--exclude-ip", action="append", default=[], help="e.g. the server itself (tests)"
        )

    def handle(self, *args, paths, until=None, dry_run=False, exclude_ip=(), **_):
        if until:
            cutoff = datetime.fromisoformat(until)
        else:
            first = PageView.objects.filter(source=PageView.Source.BEACON).order_by("created_at")
            cutoff = first.values_list("created_at", flat=True).first() or datetime.max.replace(
                tzinfo=datetime.now().astimezone().tzinfo
            )
        launch = datetime.fromisoformat(settings.ANALYTICS_LAUNCH_AT)
        salt = settings.SECRET_KEY.encode()

        hits: list[tuple[datetime, str, str, str, str]] = []  # time, ip, ua, site, page
        statics: dict[tuple[str, str], list[datetime]] = {}
        icons: set[tuple[str, str]] = set()
        lines = 0
        for path in paths:
            opener = gzip.open if path.endswith(".gz") else open
            with opener(path, "rt", errors="replace") as fh:
                for raw in fh:
                    lines += 1
                    m = LINE.match(raw)
                    if not m or m["method"] != "GET" or m["status"][0] not in "23":
                        continue
                    if m["ip"] in exclude_ip:
                        continue
                    ref = urlsplit(m["referer"])
                    site = SITES.get(ref.hostname or "")
                    if ref.scheme != "https" or not site or useragent.is_bot(m["ua"]):
                        continue
                    at = datetime.strptime(m["time"], "%d/%b/%Y:%H:%M:%S %z")
                    if not launch <= at < cutoff:
                        continue
                    if ICON.match(m["path"]):
                        icons.add((m["ip"], m["ua"]))
                    if STATIC.search(m["path"]):
                        statics.setdefault((m["ip"], m["ua"]), []).append(at)
                    hits.append((at, m["ip"], m["ua"], site, ref.path or "/"))

        real = {who for who, times in statics.items() if who in icons and real_browser(times)}
        last_view: dict[tuple, datetime] = {}
        sessions: dict[str, tuple[str, datetime]] = {}
        rows: list[PageView] = []
        for at, ip, ua, site, page in sorted(hits):
            if (ip, ua) not in real:
                continue
            visitor = hashlib.sha256(salt + ip.encode() + ua.encode()).hexdigest()[:32]
            key = (visitor, site, page)
            if key in last_view and at - last_view[key] < SAME_VIEW:
                continue
            last_view[key] = at
            sid, seen = sessions.get(visitor, ("", None))
            if seen is None or at - seen > SESSION_GAP:
                sid = f"log-{visitor[:16]}-{int(at.timestamp())}"
            sessions[visitor] = (sid, at)
            rows.append(
                PageView(
                    created_at=at,
                    site=site,
                    path=page[:512],
                    visitor_id=f"log-{visitor}",
                    session_id=sid,
                    device=useragent.device(ua),
                    browser=useragent.browser(ua),
                    os=useragent.os_name(ua),
                    source=PageView.Source.LOG,
                )
            )
        visitors = len({r.visitor_id for r in rows})
        self.stdout.write(
            f"{lines} log lines, {len(statics)} browsers, {len(real)} real, "
            f"{len(rows)} page views, {visitors} visitors "
            f"(before {cutoff.isoformat()})"
        )
        if dry_run:
            return
        with transaction.atomic():
            PageView.objects.filter(source=PageView.Source.LOG).delete()
            PageView.objects.bulk_create(rows, batch_size=1000)
        self.stdout.write("imported")
