"""Page views of xosting.net, auth.xosting.net and my.xosting.net.

Anonymous: a random visitor id kept in a first-party cookie (shared by the three sites),
no IP address, no account id. Views older than the beacon (from the site's launch) are
rebuilt from the nginx access log by ``import_access_log`` and marked ``source=log``.
"""

from django.db import models


class Site(models.TextChoices):
    LANDING = "landing", "xosting.net"
    AUTH = "auth", "auth.xosting.net"
    MY = "my", "my.xosting.net"


class Device(models.TextChoices):
    DESKTOP = "desktop", "Desktop"
    MOBILE = "mobile", "Mobile"
    TABLET = "tablet", "Tablet"


class PageView(models.Model):
    class Source(models.TextChoices):
        BEACON = "beacon", "Beacon"
        LOG = "log", "Access log"

    created_at = models.DateTimeField(db_index=True)
    site = models.CharField(max_length=16, choices=Site.choices)
    path = models.CharField(max_length=512)
    visitor_id = models.CharField(max_length=64)
    session_id = models.CharField(max_length=64)
    referrer_host = models.CharField(max_length=255, blank=True)
    utm_source = models.CharField(max_length=64, blank=True)
    device = models.CharField(max_length=16, choices=Device.choices)
    browser = models.CharField(max_length=32, blank=True)
    os = models.CharField(max_length=32, blank=True)
    language = models.CharField(max_length=16, blank=True)
    source = models.CharField(max_length=8, choices=Source.choices, default=Source.BEACON)

    class Meta:
        indexes = [
            models.Index(fields=["site", "created_at"]),
            models.Index(fields=["visitor_id", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.site}{self.path} {self.created_at:%Y-%m-%d %H:%M}"
