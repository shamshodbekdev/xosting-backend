"""Statistics for the admin panel: visitors, page views and sign-ups over a period."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Count, QuerySet
from django.db.models.functions import TruncDay, TruncHour
from django.utils import timezone

from apps.accounts.models import Role, User

from .models import PageView, Site

TZ = ZoneInfo("Asia/Tashkent")

# key -> (length, label); "all" = since the launch
RANGES: dict[str, timedelta | None] = {
    "1h": timedelta(hours=1),
    "5h": timedelta(hours=5),
    "10h": timedelta(hours=10),
    "20h": timedelta(hours=20),
    "1d": timedelta(days=1),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
    "180d": timedelta(days=180),
    "365d": timedelta(days=365),
    "all": None,
}
REALTIME = timedelta(minutes=5)
TOP = 10


def launch_at() -> datetime:
    return datetime.fromisoformat(settings.ANALYTICS_LAUNCH_AT)


@dataclass
class Period:
    key: str
    start: datetime
    end: datetime
    bucket: str  # "hour" | "day"

    @property
    def previous(self) -> Period | None:
        if self.key == "all":
            return None
        length = self.end - self.start
        start = max(self.start - length, launch_at())
        if start >= self.start:
            return None
        return Period(self.key, start, self.start, self.bucket)


def period(key: str, now: datetime | None = None) -> Period:
    now = now or timezone.now()
    length = RANGES[key]
    start = launch_at() if length is None else max(now - length, launch_at())
    span = now - start
    return Period(key, start, now, "hour" if span <= timedelta(days=7) else "day")


def views(p: Period, site: str | None) -> QuerySet[PageView]:
    qs = PageView.objects.filter(created_at__gte=p.start, created_at__lt=p.end)
    return qs.filter(site=site) if site else qs


def signups(p: Period) -> QuerySet[User]:
    return User.objects.filter(role=Role.CUSTOMER, date_joined__gte=p.start, date_joined__lt=p.end)


def totals(p: Period, site: str | None) -> dict:
    agg = views(p, site).aggregate(
        pageviews=Count("id"),
        visitors=Count("visitor_id", distinct=True),
        sessions=Count("session_id", distinct=True),
    )
    agg["signups"] = signups(p).count()
    agg["conversion"] = round(100 * agg["signups"] / agg["visitors"], 2) if agg["visitors"] else 0
    return agg


def _buckets(p: Period) -> list[datetime]:
    step = timedelta(hours=1) if p.bucket == "hour" else timedelta(days=1)
    local = p.start.astimezone(TZ)
    first = (
        local.replace(minute=0, second=0, microsecond=0)
        if p.bucket == "hour"
        else local.replace(hour=0, minute=0, second=0, microsecond=0)
    )
    out, t = [], first
    end = p.end.astimezone(TZ)
    while t <= end:
        out.append(t)
        t = (t + step).astimezone(TZ)
    return out


def timeseries(p: Period, site: str | None) -> list[dict]:
    trunc = TruncHour if p.bucket == "hour" else TruncDay
    rows = (
        views(p, site)
        .annotate(t=trunc("created_at", tzinfo=TZ))
        .values("t")
        .annotate(pageviews=Count("id"), visitors=Count("visitor_id", distinct=True))
    )
    joined = (
        signups(p).annotate(t=trunc("date_joined", tzinfo=TZ)).values("t").annotate(n=Count("id"))
    )

    def key(t: datetime) -> str:
        return t.astimezone(TZ).isoformat()

    by_t = {key(r["t"]): r for r in rows}
    joined_t = {key(r["t"]): r["n"] for r in joined}
    return [
        {
            "t": key(t),
            "visitors": by_t.get(key(t), {}).get("visitors", 0),
            "pageviews": by_t.get(key(t), {}).get("pageviews", 0),
            "signups": joined_t.get(key(t), 0),
        }
        for t in _buckets(p)
    ]


def top(qs: QuerySet[PageView], *fields: str, exclude_blank: str | None = None) -> list[dict]:
    if exclude_blank:
        qs = qs.exclude(**{exclude_blank: ""})
    return list(
        qs.values(*fields)
        .annotate(visitors=Count("visitor_id", distinct=True), pageviews=Count("id"))
        .order_by("-visitors", "-pageviews")[:TOP]
    )


def summary(key: str, site: str | None, now: datetime | None = None) -> dict:
    now = now or timezone.now()
    p = period(key, now)
    qs = views(p, site)
    prev = p.previous
    since_launch = period("all", now)
    realtime = PageView.objects.filter(created_at__gte=now - REALTIME)
    if site:
        realtime = realtime.filter(site=site)
    first_beacon = PageView.objects.filter(source=PageView.Source.BEACON).order_by("created_at")
    first_beacon = first_beacon.values_list("created_at", flat=True).first()
    return {
        "range": key,
        "site": site or "all",
        "start": p.start.astimezone(TZ).isoformat(),
        "end": p.end.astimezone(TZ).isoformat(),
        "bucket": p.bucket,
        "launch_at": launch_at().astimezone(TZ).isoformat(),
        "days_since_launch": (now - launch_at()).days + 1,
        "tracking_since": first_beacon.astimezone(TZ).isoformat() if first_beacon else None,
        "totals": totals(p, site),
        "previous": totals(prev, site) if prev else None,
        "since_launch": totals(since_launch, site),
        "online_now": realtime.aggregate(n=Count("visitor_id", distinct=True))["n"],
        "series": timeseries(p, site),
        "sites": [{"site": s, "label": Site(s).label, **_site_totals(p, s)} for s in Site.values],
        "pages": top(qs, "site", "path"),
        "referrers": top(qs, "referrer_host", exclude_blank="referrer_host"),
        "devices": top(qs, "device"),
        "browsers": top(qs, "browser"),
        "systems": top(qs, "os"),
        "new_visitors": _new_visitors(p, site),
    }


def _site_totals(p: Period, site: str) -> dict:
    return views(p, site).aggregate(
        visitors=Count("visitor_id", distinct=True), pageviews=Count("id")
    )


def _new_visitors(p: Period, site: str | None) -> int:
    """Visitors whose first ever view falls in the period."""
    seen_before = PageView.objects.filter(created_at__lt=p.start)
    if site:
        seen_before = seen_before.filter(site=site)
    return (
        views(p, site)
        .exclude(visitor_id__in=seen_before.values("visitor_id"))
        .aggregate(n=Count("visitor_id", distinct=True))["n"]
    )


__all__ = ["RANGES", "summary"]
