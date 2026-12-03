import json
import logging
from pathlib import Path

import pytest

from app.broadcast import parse_buttons
from app.crypto import TokenCipher, mask
from app.redact import REDACTED, RedactingFilter, RedactingFormatter, contains_token, extract_token, redact
from app.render import (
    ERRORS,
    UPDATE_TYPES,
    explain,
    gen_secret,
    render_webhook_info,
    tashkent,
    valid_secret,
    validate_url,
)

TOKEN = "123456789:AbCdEfGhIjKlMnOpQrStUvWxYz012345678"


# ---------------------------------------------------------------------- redaction
def test_redact_variants():
    assert redact(f"x {TOKEN} y") == f"x {REDACTED} y"
    assert redact(f"https://api.telegram.org/bot{TOKEN}/getMe") == f"https://api.telegram.org/bot{REDACTED}/getMe"
    assert redact("12:34 and 1234:short") == "12:34 and 1234:short"
    assert contains_token(f"my token is {TOKEN}, thanks")
    assert not contains_token("no token here 123456789:short")


def test_extract_token():
    assert extract_token(f"  {TOKEN}  ") == TOKEN
    assert extract_token(f"bot{TOKEN}") == TOKEN
    assert extract_token(f"https://api.telegram.org/bot{TOKEN}/getMe") == TOKEN
    assert extract_token(f"token {TOKEN}") is None
    assert extract_token("hello") is None


def test_log_formatter_and_filter_redact_traceback(caplog):
    logger = logging.getLogger("t")
    rec = None
    try:
        raise RuntimeError(f"POST https://api.telegram.org/bot{TOKEN}/setWebhook failed")
    except RuntimeError:
        rec = logger.makeRecord(
            "t", logging.ERROR, __file__, 1, "call %s", (TOKEN,), exc_info=__import__("sys").exc_info()
        )
    out = RedactingFormatter("%(message)s").format(rec)
    assert TOKEN not in out and REDACTED in out
    RedactingFilter().filter(rec)
    assert TOKEN not in rec.msg and rec.args is None


# ---------------------------------------------------------------------- encryption
def test_encryption_roundtrip_and_properties():
    k = TokenCipher.new_key()
    c = TokenCipher([k])
    a, b = c.encrypt(TOKEN), c.encrypt(TOKEN)
    assert TOKEN.encode() not in a and a != b  # random IV
    assert c.decrypt(a) == TOKEN
    assert TokenCipher([TokenCipher.new_key()]).decrypt(a) is None  # wrong key
    assert c.decrypt(b"garbage") is None


def test_key_rotation():
    old, new = TokenCipher.new_key(), TokenCipher.new_key()
    blob = TokenCipher([old]).encrypt(TOKEN)
    assert TokenCipher([new, old]).decrypt(blob) == TOKEN
    assert TokenCipher([new]).decrypt(blob) is None


def test_mask_never_reveals_token():
    m = mask(TOKEN)
    assert m == "123456789:••••5678" and TOKEN not in m and not contains_token(m)


def test_empty_key_rejected():
    with pytest.raises(ValueError):
        TokenCipher([])


# ---------------------------------------------------------------------- validation / rendering
@pytest.mark.parametrize(
    "url,ok",
    [
        ("https://example.uz/hook", True),
        ("https://example.uz:8443/hook", True),
        ("https://example.uz:88/x", True),
        ("https://example.uz:80/x", True),
        ("https://example.uz:443/x", True),
        ("http://example.uz/hook", False),
        ("https://example.uz:8080/hook", False),
        ("https://u:p@example.uz/hook", False),
        ("https://example.uz/hook#x", False),
        ("https:///nohost", False),
        ("", False),
        ("https://" + "a" * 2050 + ".uz", False),
    ],
)
def test_validate_url(url, ok):
    assert (validate_url("uz", url) is None) == ok


def test_secret_rules():
    s = gen_secret()
    assert len(s) == 48 and valid_secret(s)
    assert not valid_secret("has space") and not valid_secret("") and not valid_secret("x" * 257)
    assert valid_secret("A-z_0" * 51)


def test_explain_uses_site_texts():
    ex = explain("uz", "Wrong response from the webhook: 502 Bad Gateway", "webhook")
    assert ERRORS["uz"]["http502"][0] in ex
    assert ERRORS["ru"]["http502"][0] in explain(
        "ru", "Wrong response from the webhook: 504 Gateway Timeout", "webhook"
    )
    assert ERRORS["uz"]["sslVerify"][0] in explain(
        "uz", "SSL error {error:0A000086:SSL routines::certificate verify failed}", "webhook"
    )
    assert explain("uz", "Not Found", "webhook") == ""  # api-only rule
    assert ERRORS["uz"]["notFoundToken"][0] in explain("uz", "Not Found", "api")


def test_tashkent_time():
    assert tashkent(1764756000) == "2025-12-03 15:00:00"


def test_webhook_info_highlights_errors():
    r = {"url": "https://e.uz/h", "has_custom_certificate": False, "pending_update_count": 12,
         "last_error_date": 1764756000, "last_error_message": "Wrong response from the webhook: 502 Bad Gateway",
         "last_synchronization_error_date": 1764756060, "max_connections": 40}  # fmt: skip
    text = render_webhook_info("uz", r, now=1764756100)
    assert "🔴" in text and "502 Bad Gateway" in text and "2025-12-03 15:00:00" in text
    assert ERRORS["uz"]["http502"][0] in text
    assert "🟠" in text and "2025-12-03 15:01:00" in text
    assert "12" in text  # pending warning
    for key in r:
        assert f"<code>{key}</code>" in text  # every field shown


def test_site_texts_in_sync():
    """site_texts.json must match the website's i18n.js (exported by scripts/export_site_texts.mjs)."""
    here = Path(__file__).resolve()
    js = next((p / "deploy/bot-site/public/assets/i18n.js" for p in here.parents
               if (p / "deploy/bot-site/public/assets/i18n.js").exists()), here / "missing")  # fmt: skip
    data = json.loads((Path(__file__).resolve().parents[1] / "app/site_texts.json").read_text())
    if not js.exists():
        pytest.skip("website source not in this build context")
    src = js.read_text()
    for name in UPDATE_TYPES:
        assert f'"{name}"' in src
    for key in data["errors"]["uz"]:
        assert f"    {key}: [" in src


# ---------------------------------------------------------------------- broadcast buttons
def test_parse_buttons():
    rows, err = parse_buttons("Sayt | https://xosting.net\nA | https://a.uz ;; B | https://b.uz")
    assert err is None and rows == [[{"text": "Sayt", "url": "https://xosting.net"}],
                                    [{"text": "A", "url": "https://a.uz"}, {"text": "B", "url": "https://b.uz"}]]  # fmt: skip
    assert parse_buttons("no pipe here")[1]
    assert parse_buttons("X | javascript:alert(1)")[1]
    assert parse_buttons("")[1]
