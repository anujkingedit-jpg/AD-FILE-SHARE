"""v4.9.31 — guided shortener add (/addshortener) + generic family support.

Every HTTP call is a fake transport: no provider, no key, no network.
Run: pytest -q --asyncio-mode=auto test_v4931_shortener_wizard.py
"""
import os
os.environ['MONGO_URI'] = ''
os.environ.setdefault('BOT1_TOKEN', '111111111:offline-sw-one')
os.environ.setdefault('BOT2_TOKEN', '222222222:offline-sw-two')

from types import SimpleNamespace as NS

import httpx
import pytest

from test_root_index import isolate  # noqa: F401  (autouse offline Mongo)

import bot1_admin as admin
import db
import shortener


# ── fakes ─────────────────────────────────────────────────────
class Resp:
    def __init__(self, status=200, payload=None, text="", content_type="text/plain"):
        self.status_code = status
        self._payload = payload
        self.text = text
        self.headers = {"content-type": content_type}

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class Msg:
    def __init__(self, text=""):
        self.text = text
        self.replies = []
        self.reply_markups = []
        self.deleted = False

    async def reply_text(self, text, **kw):
        self.replies.append(text)
        self.reply_markups.append(kw.get("reply_markup"))
        return NS(message_id=1)

    async def delete(self):
        self.deleted = True


class Upd:
    def __init__(self, text="", uid=999):
        self.message = Msg(text)
        self.effective_message = self.message
        self.effective_user = NS(id=uid)
        self.effective_chat = NS(id=uid)
        self.callback_query = None


class Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append(text)
        return NS(message_id=2)


class Ctx:
    def __init__(self, bot, args=None):
        self.bot = bot
        self.args = list(args or [])


@pytest.fixture(autouse=True)
def fresh_wizard():
    admin._SHORT_WIZARD.clear()
    yield
    admin._SHORT_WIZARD.clear()


def transport(monkeypatch, reply):
    """Patch every provider call. `reply` is a Resp or a callable(url)."""
    calls = []

    async def fake_request(method, url, **kw):
        calls.append((method, url, kw.get("params")))
        return reply(url) if callable(reply) else reply

    monkeypatch.setattr(shortener.outbound, "request", fake_request)
    return calls


async def send(uid, text, bot=None):
    upd = Upd(text, uid=uid)
    ctx = Ctx(bot or Bot())
    await admin.shortener_wizard_handler(upd, ctx)
    return upd.message


async def start(uid=999, domain=None, bot=None):
    upd = Upd("", uid=uid)
    ctx = Ctx(bot or Bot(), [domain] if domain else [])
    await admin.cmd_addshortener(upd, ctx)
    return upd.message


def has_button(markup, prefix):
    return any((b.callback_data or "").startswith(prefix)
               for row in (markup.inline_keyboard if markup else [])
               for b in row)


# ── happy path ────────────────────────────────────────────────
async def test_wizard_happy_path_bare_domain(monkeypatch):
    calls = transport(monkeypatch, Resp(text="https://vplink.in/xyz123"))
    m = await start()
    assert "domain" in m.replies[-1] and has_button(m.reply_markups[-1], "sw:cancel")
    m2 = await send(999, "vplink.in")
    assert "API key" in m2.replies[-1] and "vplink.in" in m2.replies[-1]
    m3 = await send(999, "SECRETKEY123")
    out = m3.replies[-1]
    assert "Shortener added" in out
    assert "vplink" in out
    assert "https://vplink.in/api" in out
    assert "SECR...Y123" in out and "SECRETKEY123" not in out
    assert "✅" in out
    doc = await db.get_shortener("vplink")
    assert doc["api_base"] == "https://vplink.in/api"
    assert doc["status"] == "active"
    assert calls and calls[0][0] == "GET"
    assert calls[0][2]["format"] == "text"
    # the key never lands in a reply
    assert all("SECRETKEY123" not in r for r in m2.replies + m3.replies)


async def test_wizard_accepts_a_full_base_and_keeps_it(monkeypatch):
    transport(monkeypatch, Resp(payload={"status": "success",
                                        "shortenedUrl": "https://arolinks.com/a1"}))
    await start(domain="https://arolinks.com/api")
    m = await send(999, "KEY12345")
    assert "https://arolinks.com/api" in m.replies[-1]
    doc = await db.get_shortener("arolinks")
    assert doc["api_base"] == "https://arolinks.com/api"


async def test_wizard_keeps_a_custom_path_when_the_test_succeeds(monkeypatch):
    transport(monkeypatch, Resp(payload={"short_url": "https://x.com/q"}))
    await start(domain="https://short.example.com/v2/api")
    m = await send(999, "KEY12345")
    assert "added" in m.replies[-1].lower()
    doc = await db.get_shortener("short")
    assert doc["api_base"] == "https://short.example.com/v2/api"


# ── failures leave nothing saved ──────────────────────────────
async def test_provider_error_payload_is_shown_and_nothing_is_saved(monkeypatch):
    transport(monkeypatch, Resp(payload={"status": "error",
                                        "message": "Invalid API token"}))
    await start(domain="vplink.in")
    m = await send(999, "BADKEY123")
    out = m.replies[-1]
    assert "nothing was saved" in out
    assert "Invalid API token" in out
    assert has_button(m.reply_markups[-1], "sw:retry")
    assert await db.get_shortener("vplink") is None


async def test_html_landing_page_is_not_a_family_api(monkeypatch):
    transport(monkeypatch, Resp(text="<html><body>Welcome to our site</body></html>",
                                content_type="text/html"))
    await start(domain="notashortener.com")
    m = await send(999, "KEY12345")
    assert "does not look like a shortener API" in m.replies[-1]
    assert await db.get_shortener("notashortener") is None


async def test_timeout_is_reported_and_nothing_is_saved(monkeypatch):
    async def boom(method, url, **kw):
        raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(shortener.outbound, "request", boom)
    await start(domain="slow.example.com")
    m = await send(999, "KEY12345")
    assert "did not answer in time" in m.replies[-1]
    assert await db.get_shortener("slow") is None


async def test_http_405_explains_the_post_api_mismatch(monkeypatch):
    transport(monkeypatch, Resp(status=405))
    await start(domain="postonly.example.com")
    m = await send(999, "KEY12345")
    assert "405" in m.replies[-1] and "POST" in m.replies[-1]


# ── cancel at every step ──────────────────────────────────────
async def test_cancel_at_domain_step():
    await start()
    m = await send(999, "/cancel")
    assert "cancelled" in m.replies[-1]
    assert 999 not in admin._SHORT_WIZARD


async def test_cancel_at_key_step(monkeypatch):
    transport(monkeypatch, Resp(text="https://vplink.in/x"))
    await start(domain="vplink.in")
    m = await send(999, "/cancel")
    assert "cancelled" in m.replies[-1]
    assert await db.get_shortener("vplink") is None


async def test_cancel_at_name_step(monkeypatch):
    await db.add_shortener("vplink", "https://vplink.in/api", "OLDKEY")
    transport(monkeypatch, Resp(text="https://vplink.in/x"))
    await start(domain="vplink.in")
    m = await send(999, "KEY12345")
    assert "already exists" in m.replies[-1]
    m2 = await send(999, "/cancel")
    assert "cancelled" in m2.replies[-1]
    assert (await db.get_shortener("vplink"))["api_key"] == "OLDKEY"


# ── name clash ────────────────────────────────────────────────
async def test_name_clash_asks_for_another_name_then_saves(monkeypatch):
    await db.add_shortener("vplink", "https://old.example/api", "OLDKEY")
    transport(monkeypatch, Resp(text="https://vplink.in/new"))
    await start(domain="vplink.in")
    m = await send(999, "NEWKEY123")
    assert "already exists" in m.replies[-1]
    m2 = await send(999, "vplink2")
    assert "Shortener added" in m2.replies[-1]
    assert (await db.get_shortener("vplink"))["api_key"] == "OLDKEY"
    assert (await db.get_shortener("vplink2"))["api_base"] == "https://vplink.in/api"


# ── domain validation ─────────────────────────────────────────
@pytest.mark.parametrize("bad", ["vplink", "not a domain", "ftp://vplink.in",
                                 "http://1.2.3.4", "localhost", "vplink.in:8080",
                                 "user@vplink.in"])
async def test_invalid_domains_are_rejected_with_a_clear_message(bad):
    m = await start(domain=bad)
    assert "⚠️" in m.replies[-1]
    assert 999 in admin._SHORT_WIZARD
    assert admin._SHORT_WIZARD[999]["step"] == "domain"


def test_normalisation_rules():
    assert admin._normalise_shortener_domain("vplink.in") == (
        "vplink.in", "https://vplink.in/api")
    assert admin._normalise_shortener_domain("https://vplink.in") == (
        "vplink.in", "https://vplink.in/api")
    assert admin._normalise_shortener_domain("https://vplink.in/") == (
        "vplink.in", "https://vplink.in/api")
    assert admin._normalise_shortener_domain("https://vplink.in/api/") == (
        "vplink.in", "https://vplink.in/api")
    assert admin._normalise_shortener_domain("https://x.example.com/custom") == (
        "x.example.com", "https://x.example.com/custom")
    assert admin._site_from_host("www.arolinks.com") == "arolinks"
    with pytest.raises(ValueError):
        admin._normalise_shortener_domain("http://10.0.0.5/api")


# ── old one-line syntax unchanged ─────────────────────────────
async def test_one_line_shortenerapi_add_still_works(monkeypatch):
    transport(monkeypatch, Resp(text="https://gplinks.in/abc"))
    upd = Upd("/shortenerapi add gplink https://gplinks.in/api KEY12345")
    await admin.cmd_shortenerapi(upd, Ctx(Bot(), ["add", "gplink",
                                                 "https://gplinks.in/api",
                                                 "KEY12345"]))
    out = upd.message.replies[-1]
    assert "added to the rotation" in out
    doc = await db.get_shortener("gplink")
    assert doc["api_base"] == "https://gplinks.in/api"


async def test_shortenerapi_add_without_args_starts_the_wizard(monkeypatch):
    upd = Upd("/shortenerapi add")
    await admin.cmd_shortenerapi(upd, Ctx(Bot(), ["add"]))
    assert "step 1 of 2" in upd.message.replies[-1]
    assert 999 in admin._SHORT_WIZARD


# ── the added provider is used for real link generation ───────
async def test_added_provider_serves_links_in_rotation(monkeypatch):
    transport(monkeypatch, Resp(text="https://vplink.in/rot1"))
    await start(domain="vplink.in")
    await send(999, "KEY12345")
    # link generation now goes through the wizard-added provider
    monkeypatch.setattr(shortener.outbound, "request",
                        lambda *a, **kw: _ok("https://vplink.in/rot1"))
    url = await shortener.shorten("https://t.me/gate?start=file_x", user_id=5)
    assert url == "https://vplink.in/rot1"
    # paused -> skipped entirely, so the caller fails open
    await db.set_shortener_status("vplink", "paused")
    assert await shortener.shorten("https://t.me/gate?start=file_x", user_id=5) is None


async def _ok(text):
    return Resp(text=text)
