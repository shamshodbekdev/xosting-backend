# ruff: noqa: E501  (access log lines are long by nature)
import json
from datetime import timedelta

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.accounts.models import Role, User
from apps.accounts.serializers import issue_tokens
from apps.analytics import stats
from apps.analytics.models import PageView

pytestmark = pytest.mark.django_db(transaction=True)

COLLECT = "/api/v1/auth/analytics/collect"
SUMMARY = "/api/v1/auth/analytics/summary"
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/142.0.0.0 Safari/537.36"
)
IPHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 26_3 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/26.0 Mobile/15E148 Safari/604.1"
)


def beacon(api_client, ua=CHROME, **data):
    body = {"site": "landing", "path": "/", "visitor": "visitor-0001", "session": "session-01"}
    body.update(data)
    return api_client.post(
        COLLECT, data=json.dumps(body), content_type="text/plain", HTTP_USER_AGENT=ua
    )


@pytest.fixture
def staff(db):
    return User.objects.create_user(
        email="ops@xosting.net", password="x-Pass-12345", role=Role.STAFF
    )


def as_user(api_client, user):
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(user)['access']}")
    return api_client


def test_beacon_records_an_anonymous_view(api_client):
    response = beacon(
        api_client,
        ua=IPHONE,
        path="/ru?utm_source=telegram",
        referrer="https://www.google.com/search?q=hosting",
        lang="ru-RU",
    )
    assert response.status_code == 204
    view = PageView.objects.get()
    assert (view.site, view.path, view.referrer_host, view.utm_source) == (
        "landing",
        "/ru",
        "google.com",
        "telegram",
    )
    assert (view.device, view.browser, view.os, view.source) == (
        "mobile",
        "Safari",
        "iOS",
        "beacon",
    )


def test_own_sites_are_not_referrers(api_client):
    beacon(api_client, site="auth", referrer="https://xosting.net/ru")
    assert PageView.objects.get().referrer_host == ""


@pytest.mark.parametrize(
    "ua,data",
    [
        ("Googlebot/2.1 (+http://www.google.com/bot.html) Mozilla/5.0 compatible", {}),
        ("curl/8.4.0", {}),
        (CHROME, {"site": "evil"}),
        (CHROME, {"path": "https://evil.example/"}),
        (CHROME, {"visitor": "x"}),
    ],
)
def test_bots_and_bad_input_are_ignored(api_client, ua, data):
    assert beacon(api_client, ua=ua, **data).status_code == 204
    assert not PageView.objects.exists()


def test_summary_is_staff_only(api_client, user):
    assert api_client.get(SUMMARY).status_code == 401
    assert as_user(api_client, user).get(SUMMARY).status_code == 403


def test_summary_counts_visitors_views_and_signups(api_client, staff, settings):
    settings.ANALYTICS_LAUNCH_AT = "2020-01-01T00:00:00+05:00"
    now = timezone.now()
    for minutes, visitor, path in (
        (10, "a", "/"),
        (20, "a", "/ru"),
        (30, "b", "/"),
        (3000, "c", "/"),
    ):
        PageView.objects.create(
            created_at=now - timedelta(minutes=minutes),
            site="landing",
            path=path,
            visitor_id=f"visitor-{visitor}",
            session_id=f"session-{visitor}",
            device="desktop",
        )
    User.objects.create_user(email="new@example.com", password="x-Pass-12345")
    old = User.objects.create_user(email="old@example.com", password="x-Pass-12345")
    User.objects.filter(pk=old.pk).update(date_joined=now - timedelta(days=3))

    data = as_user(api_client, staff).get(SUMMARY, {"range": "1h"}).json()
    assert data["totals"] == {
        "pageviews": 3,
        "visitors": 2,
        "sessions": 2,
        "signups": 1,
        "conversion": 50.0,
    }
    assert data["bucket"] == "hour" and len(data["series"]) in (1, 2)
    assert sum(b["pageviews"] for b in data["series"]) == 3
    assert data["pages"][0] == {"site": "landing", "path": "/", "visitors": 2, "pageviews": 2}
    assert data["online_now"] == 0
    assert data["new_visitors"] == 2

    week = api_client.get(SUMMARY, {"range": "7d"}).json()
    assert (week["totals"]["visitors"], week["totals"]["signups"]) == (3, 2)
    assert week["since_launch"]["signups"] >= 2


def test_every_range_is_answered(api_client, staff):
    client = as_user(api_client, staff)
    for key in stats.RANGES:
        data = client.get(SUMMARY, {"range": key}).json()
        assert data["range"] == key and data["series"], key
    assert client.get(SUMMARY, {"range": "2w"}).status_code == 400


def test_ranges_never_start_before_the_launch(settings):
    settings.ANALYTICS_LAUNCH_AT = (timezone.now() - timedelta(days=2)).isoformat()
    p = stats.period("365d")
    assert p.start == stats.launch_at() and p.bucket == "hour"
    assert stats.period("all").start == stats.launch_at()


def test_import_access_log(tmp_path, settings):
    settings.ANALYTICS_LAUNCH_AT = "2026-12-01T00:00:00+05:00"
    log = tmp_path / "access.log"

    def hit(ip, at, path, ref, ua=CHROME, status=200):
        return (
            f'{ip} - - [02/Dec/2026:{at} +0000] "GET {path} HTTP/2.0" {status} 9 "{ref}" "{ua}" "-"'
        )

    lines = [
        # a real browser: html (no own referer) + a burst of assets -> one view
        hit("1.2.3.4", "12:00:00", "/", "-"),
        hit("1.2.3.4", "12:00:01", "/_next/static/a.js", "https://xosting.net/"),
        hit("1.2.3.4", "12:00:01", "/_next/static/b.js", "https://xosting.net/"),
        hit("1.2.3.4", "12:00:02", "/favicon.ico", "https://xosting.net/"),
        # same visitor opens auth (one asset is enough once the browser is known as real)
        hit("1.2.3.4", "12:05:00", "/x.css", "https://auth.xosting.net/register"),
        # another real visitor on a phone
        *(
            hit("5.6.7.8", "13:00:00", f"/_next/static/{n}.js", "https://xosting.net/ru", IPHONE)
            for n in range(3)
        ),
        hit("5.6.7.8", "13:00:01", "/apple-touch-icon.png", "https://xosting.net/ru", IPHONE),
        # a headless renderer: loads the whole page but never the site icon
        *(
            hit("6.6.6.6", "13:00:00", f"/_next/static/{n}.js", "https://xosting.net/", IPHONE)
            for n in range(5)
        ),
        # bots and junk
        hit("9.9.9.9", "13:00:00", "/x.js", "https://xosting.net/", "curl/8"),
        hit("9.9.9.8", "13:00:00", "/.env", "-", status=444),
        # scanners with a browser user agent: follow a redirect / fetch one chunk
        hit("7.7.7.7", "13:00:00", "/", "https://www.xosting.net/", IPHONE),
        hit("7.7.7.8", "13:00:00", "/_next/static/a.js", "https://xosting.net/"),
        hit("7.7.7.9", "13:00:00", "/_next/static/a.js", "https://xosting.net/"),
    ]
    log.write_text("\n".join(lines) + "\n")
    call_command(
        "import_access_log", str(log), until="2026-12-03T00:00:00+00:00", exclude_ip=["5.6.7.8"]
    )
    assert PageView.objects.count() == 2  # the excluded address is left out
    call_command("import_access_log", str(log), until="2026-12-03T00:00:00+00:00")
    views = PageView.objects.order_by("created_at")
    assert [(v.site, v.path) for v in views] == [
        ("landing", "/"),
        ("auth", "/register"),
        ("landing", "/ru"),
    ]
    assert len({v.visitor_id for v in views}) == 2
    assert views[0].session_id == views[1].session_id and views[2].device == "mobile"
    call_command("import_access_log", str(log), until="2026-12-03T00:00:00+00:00")
    assert PageView.objects.count() == 3  # replaced, not doubled
