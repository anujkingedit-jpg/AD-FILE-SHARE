"""v4.9.31 — DOCUMENTS (PDF etc.) under a cover post are first-class.

Drives the REAL pipeline with the repo's offline harness:
  scanner.classify_* -> root_index.stage_message -> drain_once
  (process_block/commit) -> db.group_items -> bot2.process_delivery
  -> bot2._deliver_files, with a fake Telegram bot that records every
  server-side copy_message call.

Run: pytest -q --asyncio-mode=auto test_v4931_docs_delivery.py
"""
import os
os.environ['MONGO_URI'] = ''
os.environ.setdefault('BOT1_TOKEN', '111111111:offline-docs-one')
os.environ.setdefault('BOT2_TOKEN', '222222222:offline-docs-two')

from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from test_root_index import isolate  # noqa: F401  (autouse offline Mongo)

import bot1
import bot1_admin as admin
import bot2
import config
import db
import root_index as idx
import scanner


# ── fakes ─────────────────────────────────────────────────────
class Photo:
    def __init__(self, fid):
        self.file_id = fid


class Doc:
    def __init__(self, name, mime):
        self.file_name = name
        self.mime_type = mime


class BotApiMsg:
    """python-telegram-bot Message shape used by stage_message."""

    def __init__(self, mid, caption="", photo=None, document=None, chat_id=-100):
        self.message_id = mid
        self.caption = caption
        self.photo = [Photo(photo)] if photo else None
        self.document = Doc(*document) if document else None
        self.chat_id = chat_id
        self.date = datetime(2026, 12, 3, tzinfo=timezone.utc)
        self.edit_date = None


class DeliveryBot:
    def __init__(self, membership=True):
        self.sent = []
        self.copied = []
        self.copy_kwargs = []
        self.deleted = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))
        return NS(message_id=9000 + len(self.sent))

    async def copy_message(self, chat_id, from_chat_id, message_id, **kw):
        self.copied.append((chat_id, from_chat_id, message_id))
        self.copy_kwargs.append(kw)
        return NS(message_id=8000 + len(self.copied))

    async def forward_message(self, chat_id, from_chat_id, message_id, **kw):
        return NS(message_id=7000 + len(self.copied))

    async def send_photo(self, chat_id, photo, **kw):
        self.sent.append((chat_id, f"PHOTO:{photo}", kw))
        return NS(message_id=6000 + len(self.sent))

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    async def get_chat_member(self, chat_id, user_id):
        return NS(status="member" if self.membership else "left")


class Msg:
    def __init__(self, text=""):
        self.text = text
        self.replies = []
        self.reply_markups = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)
        self.reply_markups.append(kw.get("reply_markup"))
        return NS(message_id=1)


class Upd:
    def __init__(self, text="", uid=999):
        self.message = Msg(text)
        self.effective_message = self.message
        self.effective_user = NS(id=uid, full_name="Admin", username="adm")
        self.effective_chat = NS(id=uid)
        self.callback_query = None


class Ctx:
    def __init__(self, bot, args=None):
        self.bot = bot
        self.args = list(args or [])


async def make_item(cover_id=1, videos=(), srts=(), docs=(), caption="Cover",
                    category="demo", protect=False, delete_minutes=15):
    fields = {
        "category": category, "db_message_id": cover_id,
        "cover_message_id": cover_id if cover_id else None,
        "cover_file_id": f"PHOTO{cover_id}" if cover_id else None,
        "caption": caption,
        "videos": [{"db_message_id": m, "caption": ""} for m in videos],
        "srts": [{"db_message_id": m, "caption": ""} for m in srts],
        "docs": [{"db_message_id": m, "caption": "", "file_name": f"file{m}.pdf"}
                 for m in docs],
        "file_id": f"{category}_f{cover_id}", "posted": False,
    }
    await db.upsert_item(fields)
    await db.update_category(category, {"protect_content": protect,
                                        "auto_delete_minutes": delete_minutes})
    await db.update_settings({"auto_delete_minutes": delete_minutes})
    return await db.get_item_by_file_id(fields["file_id"])


# ── classification ────────────────────────────────────────────
def test_documents_are_docs_not_subtitles():
    assert scanner.classify_from_botapi(
        BotApiMsg(2, document=("notes.pdf", "application/pdf"))) == "doc"
    assert scanner.classify_from_botapi(
        BotApiMsg(2, document=("pack.zip", "application/zip"))) == "doc"
    assert scanner.classify_from_botapi(
        BotApiMsg(2, document=("book.epub", "application/epub+zip"))) == "doc"
    assert scanner.classify_from_botapi(
        BotApiMsg(2, document=("readme.txt", "text/plain"))) == "doc"
    assert scanner.classify_from_botapi(
        BotApiMsg(2, document=("movie.mkv", "video/x-matroska"))) == "video"
    assert scanner.classify_from_botapi(
        BotApiMsg(2, document=("ep1.srt", "text/plain"))) == "srt"
    assert scanner.classify_from_botapi(
        BotApiMsg(2, photo="P")) == "cover"


def test_unknown_octet_stream_without_name_stays_a_subtitle_legacy():
    """No name + no mime keeps the pre-4.9.31 text/plain meaning; a named
    .srt is still a subtitle, everything else is a file."""
    assert scanner.classify_from_botapi(
        BotApiMsg(2, document=("ep1.srt", "application/octet-stream"))) == "srt"
    assert scanner.classify_from_botapi(
        BotApiMsg(2, document=("payload.bin", "application/octet-stream"))) == "doc"


def test_telethon_classifier_matches_botapi():
    class TDoc:
        def __init__(self, name, mime):
            self.attributes = []
            self.mime_type = mime
            self.file_name = name

    def tele_msg(name, mime):
        return NS(video=None, photo=None, animation=None,
                  document=TDoc(name, mime))

    assert scanner.classify_message(tele_msg("notes.pdf", "application/pdf")) == "doc"
    assert scanner.classify_message(tele_msg("ep.srt", "text/plain")) == "srt"
    assert scanner.classify_message(tele_msg("f.mkv", "video/x-matroska")) == "video"


# ── grouping ──────────────────────────────────────────────────
def test_group_items_orders_videos_srts_docs():
    raw = [
        {"message_id": 1, "kind": "cover", "caption": "C"},
        {"message_id": 2, "kind": "video", "caption": ""},
        {"message_id": 3, "kind": "srt", "caption": ""},
        {"message_id": 4, "kind": "doc", "caption": "", "file_name": "n.pdf"},
        {"message_id": 5, "kind": "cover", "caption": "Next"},
    ]
    items = db.group_items(raw, "demo")
    assert [i["db_message_id"] for i in items] == [1, 5]
    first = items[0]
    assert [v["db_message_id"] for v in first["videos"]] == [2]
    assert [s["db_message_id"] for s in first["srts"]] == [3]
    assert [d["db_message_id"] for d in first["docs"]] == [4]
    assert first["docs"][0]["file_name"] == "n.pdf"


def test_doc_before_any_cover_is_dropped_like_an_srt():
    raw = [{"message_id": 1, "kind": "doc", "caption": "", "file_name": "x.pdf"},
           {"message_id": 2, "kind": "cover", "caption": "C"}]
    items = db.group_items(raw, "demo")
    assert len(items) == 1
    assert items[0]["db_message_id"] == 2 and items[0]["docs"] == []


def test_doc_after_a_cover_attaches_to_that_item():
    raw = [{"message_id": 1, "kind": "cover"}, {"message_id": 2, "kind": "video"},
           {"message_id": 3, "kind": "doc", "file_name": "a.pdf"},
           {"message_id": 4, "kind": "doc", "file_name": "b.pdf"}]
    items = db.group_items(raw, "demo")
    assert len(items) == 1
    assert [d["db_message_id"] for d in items[0]["docs"]] == [3, 4]


# ── the real pipeline: stage -> commit -> files doc ───────────
async def pump(limit=4):
    for _ in range(limit):
        await db._db.root_index_jobs.update_many({}, {"$set": {"ready_at": 0}})
        if not await idx.drain_once():
            break


async def test_cover_plus_pdf_reaches_the_files_document():
    await idx.stage_message(BotApiMsg(1, caption="Cover", photo="P1"))
    await idx.stage_message(BotApiMsg(2, caption="Notes",
                                    document=("notes.pdf", "application/pdf")))
    await idx.stage_message(BotApiMsg(3, caption="Next", photo="P2"))
    await pump()
    item = await db._db.files.find_one({"category": "demo", "db_message_id": 1})
    assert item is not None, "cover block was never committed"
    assert item.get("videos") == []
    assert item.get("srts") == []
    assert [d["db_message_id"] for d in item["docs"]] == [2]
    # the raw journal keeps the file name for rescans/diagnostics
    row = await db._db.raw.find_one({"category": "demo", "message_id": 2})
    assert row["kind"] == "doc" and row["file_name"] == "notes.pdf"


# ── delivery ──────────────────────────────────────────────────
async def test_cover_plus_one_pdf_delivers_the_pdf():
    item = await make_item(cover_id=10, docs=[11], protect=True)
    tok = await db.create_token(999, item["file_id"], 10, kind="deliver")
    fb = DeliveryBot()
    delivered = await bot2.process_delivery(fb, 999, 999, item["file_id"], tok)
    assert delivered == 1
    assert [c[2] for c in fb.copied] == [11]          # the PDF, not the cover
    assert fb.copy_kwargs[0]["protect_content"] is True
    assert fb.copied[0][1] == -100                    # from the DB channel
    # queued for auto-delete exactly like a video
    pending = await db._db.deletions.find({"chat_id": 999}).to_list(None)
    assert len(pending) == 1 and pending[0]["bot"] == "bot2"
    assert (await db.get_token(tok)).get("used") is True
    assert not any("no longer available" in t for _, t, _ in fb.sent)


async def test_cover_video_pdf_delivers_video_then_srt_then_pdf():
    item = await make_item(cover_id=20, videos=[21], srts=[22], docs=[23, 24])
    tok = await db.create_token(999, item["file_id"], 10, kind="deliver")
    fb = DeliveryBot()
    await bot2.process_delivery(fb, 999, 999, item["file_id"], tok)
    assert [c[2] for c in fb.copied] == [21, 22, 23, 24]
    assert len(await db._db.deletions.find({"chat_id": 999}).to_list(None)) == 4


async def test_item_with_no_video_still_gets_a_download_button_and_delivers():
    item = await make_item(cover_id=30, docs=[31])
    await db.update_category("demo", {"post_channel_id": -777,
                                      "db_channel_id": -100})
    bot = DeliveryBot()
    posted = await bot1.do_post(bot, category="demo")
    assert posted and posted["file_id"] == item["file_id"]
    # posted as the cover photo with the Download button + 📄 badge
    photo_calls = [c for c in bot.sent if str(c[1]).startswith("PHOTO:")]
    assert photo_calls, "cover post missing"
    markup = photo_calls[0][2]["reply_markup"]
    label = markup.inline_keyboard[0][0].text
    assert "𝗗𝗼𝘄𝗻𝗹𝗼𝗮𝗱" in label and "📄" in label
    # and the button's target still delivers the PDF
    tok = await db.create_token(999, item["file_id"], 10, kind="deliver")
    fb = DeliveryBot()
    await bot2.process_delivery(fb, 999, 999, item["file_id"], tok)
    assert [c[2] for c in fb.copied] == [31]


async def test_coverless_doc_item_posts_something_with_a_button():
    item = await make_item(cover_id=None, docs=[41])
    await db.update_category("demo", {"post_channel_id": -777,
                                      "db_channel_id": -100})
    bot = DeliveryBot()
    posted = await bot1.do_post(bot, category="demo")
    assert posted and posted["file_id"] == item["file_id"]
    assert [c[2] for c in bot.copied] == [41]     # copied doc as the post
    assert bot.copied and "𝗗𝗼𝘄𝗻𝗹𝗼𝗮𝗱" in \
        bot.copy_kwargs[0]["reply_markup"].inline_keyboard[0][0].text


async def test_index_click_beyond_video_list_never_crashes():
    item = await make_item(cover_id=50, docs=[51])
    await db.update_category("demo", {"post_channel_id": -777,
                                      "db_channel_id": -100})
    fb = DeliveryBot()
    q = NS(from_user=NS(id=999), data=f"dl:{item['file_id']}:5:999",
           answer=__import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock(),
           edit_message_text=__import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock())
    upd = Upd(uid=999)
    upd.callback_query = q
    await bot2.on_download(upd, Ctx(fb))
    assert [c[2] for c in fb.copied] == [51]


async def test_long_cover_caption_still_posts_with_pdf():
    item = await make_item(cover_id=60, docs=[61], caption="x" * 1500)
    await db.update_category("demo", {"post_channel_id": -777,
                                      "db_channel_id": -100})
    bot = DeliveryBot()
    posted = await bot1.do_post(bot, category="demo")
    assert posted is not None
    photo = [c for c in bot.sent if str(c[1]).startswith("PHOTO:")]
    assert photo and len(photo[0][2]["caption"]) <= 1024


# ── rescan of OLD posts ───────────────────────────────────────
async def test_rescan_reclassifies_documents_stored_as_subtitles():
    # Simulate a row written by the old scanner: kind 'srt', LIVE rank that
    # an ordinary re-stage can never overwrite.
    await db._db.raw.insert_one({
        "category": "demo", "message_id": 1, "kind": "cover", "caption": "Old",
        "file_id": "P", "_source_rank": idx.source_rank(100, 0, True),
        "_ingest_seq": 1, "index_pending": False, "_job_notified": True})
    await db._db.raw.insert_one({
        "category": "demo", "message_id": 2, "kind": "srt", "caption": "Notes",
        "_source_rank": idx.source_rank(101, 0, True),
        "_ingest_seq": 1, "index_pending": False, "_job_notified": True})
    fixed = await idx.reclassify_docs(
        [{"message_id": 2, "kind": "doc", "caption": "Notes",
          "file_name": "notes.pdf"}], "demo")
    assert fixed == 1
    row = await db._db.raw.find_one({"category": "demo", "message_id": 2})
    assert row["kind"] == "doc" and row["file_name"] == "notes.pdf"
    # the corrected row is re-indexed
    await db._db.root_index_state.update_one({"_id": "demo"},
                                            {"$max": {"trusted_through": 3}})
    await idx.rebuild("demo", include_final=True)
    item = await db._db.files.find_one({"category": "demo", "db_message_id": 1})
    assert [d["db_message_id"] for d in item["docs"]] == [2]
    assert item["srts"] == []


async def test_rescan_keeps_real_srt_rows_as_srt():
    await db._db.raw.insert_one({
        "category": "demo", "message_id": 1, "kind": "cover", "caption": "C",
        "_source_rank": idx.source_rank(100, 0, True),
        "_ingest_seq": 1, "index_pending": False, "_job_notified": True})
    await db._db.raw.insert_one({
        "category": "demo", "message_id": 2, "kind": "srt", "caption": "",
        "_source_rank": idx.source_rank(101, 0, True),
        "_ingest_seq": 1, "index_pending": False, "_job_notified": True})
    fixed = await idx.reclassify_docs(
        [{"message_id": 2, "kind": "srt", "caption": ""}], "demo")
    assert fixed == 0
    row = await db._db.raw.find_one({"category": "demo", "message_id": 2})
    assert row["kind"] == "srt"
