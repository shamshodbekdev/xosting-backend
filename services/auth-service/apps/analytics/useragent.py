"""Just enough user-agent parsing for statistics: bots out, device, browser, OS."""

import re

BOT_RE = re.compile(
    r"bot|crawl|spider|slurp|preview|monitor|uptime|curl|wget|python|httpx|aiohttp|go-http|"
    r"java/|okhttp|libwww|scrapy|headless|phantom|lighthouse|pingdom|facebookexternalhit|"
    r"whatsapp|telegram|vkshare|semrush|ahrefs|mj12|dotbot|petal|bytespider|gptbot|claude|"
    r"zgrab|masscan|nmap|nikto|censys|expanse|scan",
    re.I,
)


def is_bot(ua: str) -> bool:
    return not ua or len(ua) < 20 or bool(BOT_RE.search(ua))


def device(ua: str) -> str:
    if re.search(r"ipad|tablet|kindle|silk|(android(?!.*mobile))", ua, re.I):
        return "tablet"
    if re.search(r"mobi|iphone|ipod|android|windows phone", ua, re.I):
        return "mobile"
    return "desktop"


def browser(ua: str) -> str:
    for name, pattern in (
        ("Yandex", r"YaBrowser"),
        ("Opera", r"OPR/|Opera"),
        ("Edge", r"Edg/|Edge/"),
        ("Samsung", r"SamsungBrowser"),
        ("Firefox", r"Firefox/|FxiOS"),
        ("Chrome", r"Chrome/|CriOS"),
        ("Safari", r"Safari/"),
    ):
        if re.search(pattern, ua):
            return name
    return "Other"


def os_name(ua: str) -> str:
    for name, pattern in (
        ("iOS", r"iPhone|iPad|iPod"),
        ("Android", r"Android"),
        ("Windows", r"Windows"),
        ("macOS", r"Mac OS X|Macintosh"),
        ("Linux", r"Linux"),
    ):
        if re.search(pattern, ua):
            return name
    return "Other"
