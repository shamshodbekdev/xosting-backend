import json
import re
from urllib.parse import parse_qs, urlsplit

from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.staff import IsStaffRole

from . import stats, useragent
from .models import PageView, Site

ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
OWN_HOSTS = {"xosting.net", "www.xosting.net", "auth.xosting.net", "my.xosting.net"}


class CollectView(APIView):
    """A page view from the sites' beacon. Anonymous; always answers 204.

    The body is JSON sent as text/plain (navigator.sendBeacon cannot send JSON without a
    CORS preflight): {"site", "path", "referrer", "visitor", "session", "lang"}.
    """

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_scope = "analytics"

    def post(self, request):
        ua = request.headers.get("User-Agent", "")
        try:
            data = json.loads(request.body or b"{}")
        except ValueError:
            data = None
        if not isinstance(data, dict) or useragent.is_bot(ua):
            return Response(status=status.HTTP_204_NO_CONTENT)
        site, path = data.get("site"), str(data.get("path") or "")
        visitor, session = str(data.get("visitor") or ""), str(data.get("session") or "")
        if (
            site not in Site.values
            or not path.startswith("/")
            or not ID_RE.match(visitor)
            or not ID_RE.match(session)
        ):
            return Response(status=status.HTTP_204_NO_CONTENT)
        url = urlsplit(path)
        referrer = urlsplit(str(data.get("referrer") or ""))
        ref_host = (referrer.hostname or "").removeprefix("www.")
        utm = parse_qs(url.query).get("utm_source", [""])[0]
        PageView.objects.create(
            created_at=timezone.now(),
            site=site,
            path=url.path[:512],
            visitor_id=visitor,
            session_id=session,
            referrer_host=""
            if f"www.{ref_host}" in OWN_HOSTS or ref_host in OWN_HOSTS
            else ref_host[:255],
            utm_source=utm[:64],
            device=useragent.device(ua),
            browser=useragent.browser(ua),
            os=useragent.os_name(ua),
            language=str(data.get("lang") or "")[:16],
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


class SummaryView(APIView):
    """Statistics for the admin panel: ?range=1h|5h|...|365d|all&site=landing|auth|my."""

    permission_classes = [IsStaffRole]

    def get(self, request):
        key = request.query_params.get("range", "7d")
        site = request.query_params.get("site") or None
        if key not in stats.RANGES or (site and site not in Site.values):
            return Response({"detail": "Unknown range or site."}, status=400)
        return Response(stats.summary(key, site))
