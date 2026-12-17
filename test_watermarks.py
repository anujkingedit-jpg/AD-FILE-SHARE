"""v5.0 — watermark wizards (Bot 1 + Bot 2), the cover cache and Bot 2's
album delivery.

Run: pytest -q -o asyncio_mode=auto test_watermarks.py
"""
import os

os.environ['MONGO_URI'] = ''
os.environ.setdefault('BOT1_TOKEN', '111111111:offline-wm-one')
os.environ.setdefault('BOT2_TOKEN', '222222222:offline-wm-two')

from io import BytesIO
from types import SimpleNamespace as NS

import pytest
from PIL import Image

from test_root_index import isolate  # noqa: F401  (autouse offline Mongo)

import bot1
import bot1_admin as admin
import bot2
import config
import db
import watermarks

ADMIN = 999
USER = 111
STORAGE = -100777
DB_CHANNEL = -100


# ── image helpers ─────────────────────────────────────────────
def image_bytes(size=(320, 180), color=(0, 0, 255, 255), fmt="PNG"):
    image = Image.new("RGBA", size, color)
    buffer = BytesIO()
    image.save(buffer, fmt)
    return buffer.getvalue()


def pixel(data, x, y):
    image = Image.open(BytesIO(data)).convert("RGB")
    return image.getpixel((x, y))


def near(color, expected, tolerance=14):
    """JPEG keeps the mark recognisable but not bit-exact."""
    return all(abs(a - b) <= tolerance for a, b in zip(color, expected))


RED = (255, 0, 0)
BLUE = (0, 0, 255)


# ── fake telegram ─────────────────────────────────────────────
class FakeBot:
    """Records every send and answers get_file with real image bytes."""

    def __init__(self, *, album_ok=True, video_ok=True, thumbnails=True,
                 files=None):
        self.album_ok = album_ok
        self.video_ok = video_ok
        self.thumbnails = thumbnails
        self.files = files or {}
        self.sent = []
        self.copies = []
        self.photos = []          # (chat_id, photo, kwargs)
        self.videos = []          # kwargs
        self.albums = []          # list of media lists
        self.deleted = []
        self._counter = 0

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))
        return NS(message_id=9000 + len(self.sent))

    async def copy_message(self, chat_id, from_chat_id, message_id, **kw):
        self.copies.append((chat_id, from_chat_id, message_id, kw))
        if chat_id == STORAGE:
            thumb = (NS(file_id=f"THUMB{message_id}")
                     if self.thumbnails else None)
            return NS(message_id=5000 + len(self.copies),
                      video=NS(file_id=f"VID{message_id}", thumbnail=thumb,
                               width=1920, height=1080, duration=90))
        if from_chat_id == -1002:  # a cover copied into an owner chat
            return NS(message_id=4000, photo=[NS(file_id="COPYPHOTO")])
        return NS(message_id=8000 + len(self.copies))

    async def send_photo(self, chat_id, photo, **kw):
        self.photos.append((chat_id, photo, kw))
        return NS(message_id=7000 + len(self.photos),
                  photo=[NS(file_id=f"PHOTOOUT{len(self.photos)}")])

    async def send_video(self, **kw):
        if not self.video_ok:
            raise RuntimeError("sendVideo refused")
        self.videos.append(kw)
        return NS(message_id=6000 + len(self.videos))

    async def send_media_group(self, chat_id, media, **kw):
        if not self.album_ok:
            raise RuntimeError("album refused")
        self.albums.append((media, kw))
        return [NS(message_id=3000 + i) for i in range(len(media))]

    async def get_file(self, file_id):
        data = self.files.get(file_id)
        if data is None and str(file_id).startswith("THUMB"):
            data = image_bytes((320, 180), (0, 0, 255, 255))
        if data is None and str(file_id).startswith("PHOTO"):
            data = image_bytes((400, 300), (0, 0, 255, 255))
        if data is None and str(file_id).startswith("MARK"):
            data = image_bytes((40, 40), (255, 0, 0, 255))

        async def _download():
            if data is None:
                raise RuntimeError("no such file")
            return bytearray(data)

        return NS(download_as_bytearray=_download)

    async def get_chat(self, chat_id):
        return NS(title="Storage", username="store")

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


# ── fake updates (wizard) ─────────────────────────────────────
class FakeMessage:
    def __init__(self, text="", photo=None, sticker=None, document=None,
                 chat_id=USER):
        self.text = text
        self.photo = [NS(file_id=photo)] if photo else None
        self.sticker = sticker
        self.document = document
        self.chat_id = chat_id
        self.replies = []
        self.edit_texts = []
        self.markups = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)
        self.markups.append(kw.get("reply_markup"))
        return NS(message_id=1)

    async def edit_message_text(self, text, **kw):
        self.edit_texts.append(text)
        self.markups.append(kw.get("reply_markup"))
        return NS(message_id=1)


class FakeQuery:
    def __init__(self, data, uid=ADMIN, message=None):
        self.data = data
        self.from_user = NS(id=uid, full_name="Admin", username="adm")
        self.message = message or FakeMessage(chat_id=uid)
        self.answers = []

    async def answer(self, text=None, **kw):
        self.answers.append(text)

    async def edit_message_text(self, text, **kw):
        self.message.edit_texts.append(text)
        self.message.markups.append(kw.get("reply_markup"))
        return NS(message_id=1)


class FakeUpdate:
    def __init__(self, text="", uid=ADMIN, message=None, query=None):
        self.message = message or FakeMessage(text, chat_id=uid)
        self.effective_message = self.message
        self.effective_user = NS(id=uid, full_name="Admin", username="adm")
        self.effective_chat = NS(id=uid)
        self.callback_query = query


class FakeContext:
    def __init__(self, bot, args=None):
        self.bot = bot
        self.args = list(args or [])


# ── fixtures ──────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def reset_state():
    bot1_wm = bot1.bot1_wizard
    bot2_wm = bot2.bot2_wizard
    bot1_wm._sessions.clear()
    bot2_wm._sessions.clear()
    yield
    bot1_wm._sessions.clear()
    bot2_wm._sessions.clear()


async def seed_globals(minutes=5):
    await db.update_settings({
        "db_channel_id": DB_CHANNEL,
        "auto_delete_minutes": minutes,
        "force_sub_channel_ids": [],
        "force_sub_channel_id": None,
        "file_caption_extra": None,
        "file_caption_extra_html": None,
        "bot2_storage_chat_id": None,
    })
    if not await db.get_category("demo"):
        await db.update_category("demo", {"db_channel_id": DB_CHANNEL,
                                          "auto_delete_minutes": minutes})


async def make_item(videos=(701, 702, 703), docs=(), srts=(), caption="Cover",
                    created_offset=0, posted=False, cover_file_id="PHOTO1"):
    await seed_globals()
    fields = {
        "file_id": "demo_f1", "category": "demo", "db_message_id": 1,
        "cover_message_id": 1, "cover_file_id": cover_file_id,
        "caption": caption,
        "videos": [{"db_message_id": m, "caption": f"v{m}"} for m in videos],
        "srts": [{"db_message_id": m, "caption": ""} for m in srts],
        "docs": [{"db_message_id": m, "caption": ""} for m in docs],
    }
    await db.upsert_item(fields)      # upsert_item never touches posted/created
    await db._db.files.update_one(
        {"file_id": "demo_f1"},
        {"$set": {"created_at": db.now() + created_offset}})
    if posted:
        await db.mark_posted(1, 900, category="demo")
    return await db.get_item_by_file_id("demo_f1")


async def add_mark(position_x=0.0, position_y=0.0, size_pct=25.0,
                   opacity=100.0, file_id="MARK1"):
    return await db.add_watermark(db.BOT2_WATERMARKS, {
        "file_id": file_id, "kind": "sticker", "position_x": position_x,
        "position_y": position_y, "size_pct": size_pct,
        "opacity": opacity})


async def add_bot1_mark(position_x=50.0, position_y=50.0, size_pct=20.0,
                        opacity=100.0, file_id="MARK1"):
    return await db.add_watermark(db.BOT1_WATERMARKS, {
        "file_id": file_id, "kind": "sticker", "position_x": position_x,
        "position_y": position_y, "size_pct": size_pct, "opacity": opacity})


# ══════════════════════════════════════════════════════════════
#  1. compositing
# ══════════════════════════════════════════════════════════════
def test_render_top_left_places_the_mark_flush():
    base = image_bytes((400, 300), (0, 0, 255, 255))
    mark = image_bytes((100, 100), (255, 0, 0, 255))
    out = watermarks.render(base, mark, 0, 0, 25, 100)
    assert near(pixel(out, 5, 5), RED)
    assert near(pixel(out, 250, 250), BLUE)


def test_render_bottom_right_and_center():
    base = image_bytes((400, 300), (0, 0, 255, 255))
    mark = image_bytes((100, 100), (255, 0, 0, 255))
    out = watermarks.render(base, mark, 100, 100, 25, 100)
    assert near(pixel(out, 395, 295), RED)
    assert near(pixel(out, 10, 10), BLUE)
    out = watermarks.render(base, mark, 50, 50, 25, 100)
    assert near(pixel(out, 200, 150), RED)
    assert near(pixel(out, 5, 5), BLUE)


def test_render_size_is_a_percentage_of_the_base_width():
    base = image_bytes((400, 300), (0, 0, 255, 255))
    mark = image_bytes((50, 50), (255, 0, 0, 255))
    out = watermarks.render(base, mark, 0, 0, 50, 100)     # 200 px wide
    assert near(pixel(out, 195, 5), RED)
    assert near(pixel(out, 210, 5), BLUE)


def test_render_opacity_blends_towards_the_base():
    base = image_bytes((400, 400), (0, 0, 255, 255))
    mark = image_bytes((100, 100), (255, 0, 0, 255))
    out = watermarks.render(base, mark, 0, 0, 25, 50)
    red, green, blue = pixel(out, 10, 10)
    assert 100 <= red <= 160 and 100 <= blue <= 160
    solid = watermarks.render(base, mark, 0, 0, 25, 100)
    assert near(pixel(solid, 10, 10), RED)


def test_render_clamps_wild_input_and_handles_a_tall_mark():
    base = image_bytes((200, 100), (0, 0, 255, 255))
    mark = image_bytes((10, 400), (255, 0, 0, 255))     # very tall
    out = watermarks.render(base, mark, 999, -50, 500, 500)
    image = Image.open(BytesIO(out))
    assert image.size == (200, 100)                     # never resized
    assert near(pixel(out, 199, 0), RED)


def test_render_rejects_a_non_image():
    with pytest.raises(ValueError):
        watermarks.render(b"not an image", image_bytes((10, 10)), 0, 0, 10, 100)


def test_describe_position_labels_and_clamps():
    assert watermarks.describe_position(0, 0).startswith("↖ Top-Left")
    assert watermarks.describe_position(100, 100).startswith("↘ Bottom-Right")
    assert watermarks.describe_position(50, 50).startswith("◎ Center")
    assert watermarks.describe_position(34, 88).startswith("Custom")
    assert watermarks.clamp_pct("nope") == 0.0
    assert watermarks.clamp_pct(250) == 100.0


def test_pick_is_none_one_or_random_among_many():
    assert watermarks.pick([]) is None
    single = [{"id": "a"}]
    assert watermarks.pick(single) is single[0]
    two = [{"id": "a"}, {"id": "b"}]
    seen = {watermarks.pick(two)["id"] for _ in range(60)}
    assert seen == {"a", "b"}


# ══════════════════════════════════════════════════════════════
#  2. the wizard (shared engine, driven through Bot 2)
# ══════════════════════════════════════════════════════════════
async def start_wizard():
    await make_item(videos=(701,))          # the preview needs a video
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    update = FakeUpdate(uid=ADMIN)
    await bot2.bot2_wizard.start(update, FakeContext(bot))
    return bot, update


def sticker(animated=False, video=False):
    return NS(file_id="MARKSTICKER", is_animated=animated, is_video=video)


async def test_wizard_step_one_asks_for_the_image():
    bot, update = await start_wizard()
    assert bot2.bot2_wizard.active(ADMIN)
    assert "step 1 of 5" in update.message.replies[-1]
    assert "static" in update.message.replies[-1].lower()


async def test_wizard_rejects_an_animated_sticker_clearly():
    bot, update = await start_wizard()
    msg = FakeMessage(sticker=sticker(animated=True), chat_id=ADMIN)
    await bot2.bot2_wizard.on_media(FakeUpdate(uid=ADMIN, message=msg),
                                   FakeContext(bot))
    assert "Animated stickers cannot be used" in msg.replies[-1]
    assert bot2.bot2_wizard._sessions[ADMIN]["step"] == "media"


async def test_wizard_rejects_a_video_sticker_clearly():
    bot, update = await start_wizard()
    msg = FakeMessage(sticker=sticker(video=True), chat_id=ADMIN)
    await bot2.bot2_wizard.on_media(FakeUpdate(uid=ADMIN, message=msg),
                                   FakeContext(bot))
    assert "Video stickers cannot be used" in msg.replies[-1]
    assert bot2.bot2_wizard._sessions[ADMIN]["step"] == "media"


async def test_wizard_accepts_a_static_sticker_then_position():
    bot, _ = await start_wizard()
    msg = FakeMessage(sticker=sticker(), chat_id=ADMIN)
    await bot2.bot2_wizard.on_media(FakeUpdate(uid=ADMIN, message=msg),
                                   FakeContext(bot))
    session = bot2.bot2_wizard._sessions[ADMIN]
    assert session["file_id"] == "MARKSTICKER" and session["kind"] == "sticker"
    assert session["step"] == "position"
    buttons = [b for row in msg.markups[-1].inline_keyboard for b in row]
    labels = [b.text for b in buttons]
    assert "🎯 Custom X/Y" in labels and len(buttons) == 7


async def test_wizard_rejects_a_non_image_document():
    bot, _ = await start_wizard()
    msg = FakeMessage(chat_id=ADMIN)
    msg.document = NS(file_id="DOC", mime_type="application/pdf")
    await bot2.bot2_wizard.on_media(FakeUpdate(uid=ADMIN, message=msg),
                                   FakeContext(bot))
    assert "not an image" in msg.replies[-1]


async def test_wizard_position_preset_then_size_then_opacity_then_preview():
    bot, _ = await start_wizard()
    await bot2.bot2_wizard.on_media(
        FakeUpdate(uid=ADMIN, message=FakeMessage(photo="MARKPHOTO", chat_id=ADMIN)),
        FakeContext(bot))
    query = FakeQuery("wm:pos:br", message=FakeMessage(chat_id=ADMIN))
    await bot2.bot2_wizard.on_callback(FakeUpdate(uid=ADMIN, query=query),
                                       FakeContext(bot))
    session = bot2.bot2_wizard._sessions[ADMIN]
    assert (session["position_x"], session["position_y"]) == (100.0, 100.0)
    assert session["step"] == "size"
    query = FakeQuery("wm:size:30", message=FakeMessage(chat_id=ADMIN))
    await bot2.bot2_wizard.on_callback(FakeUpdate(uid=ADMIN, query=query),
                                       FakeContext(bot))
    assert session["size_pct"] == 30 and session["step"] == "opacity"
    query = FakeQuery("wm:op:75", message=FakeMessage(chat_id=ADMIN))
    await bot2.bot2_wizard.on_callback(FakeUpdate(uid=ADMIN, query=query),
                                       FakeContext(bot))
    assert session["opacity"] == 75 and session["step"] == "preview"
    assert bot.photos, "a preview photo must be sent"
    caption = bot.photos[-1][2]["caption"]
    assert "Preview" in caption and "75% opacity" in caption
    buttons = [b for row in bot.photos[-1][2]["reply_markup"].inline_keyboard
               for b in row]
    assert [b.callback_data for b in buttons] == ["wm:save", "wm:restart",
                                                  "wm:cancel"]


async def test_wizard_custom_x_y_and_typed_values():
    bot, _ = await start_wizard()
    await bot2.bot2_wizard.on_media(
        FakeUpdate(uid=ADMIN, message=FakeMessage(sticker=sticker(), chat_id=ADMIN)),
        FakeContext(bot))
    query = FakeQuery("wm:pos:custom", message=FakeMessage(chat_id=ADMIN))
    await bot2.bot2_wizard.on_callback(FakeUpdate(uid=ADMIN, query=query),
                                       FakeContext(bot))
    session = bot2.bot2_wizard._sessions[ADMIN]
    assert session["step"] == "custom_x"
    # a bad answer keeps the same step
    msg = FakeMessage("banana", chat_id=ADMIN)
    await bot2.bot2_wizard.on_text(FakeUpdate(uid=ADMIN, message=msg),
                                   FakeContext(bot))
    assert session["step"] == "custom_x"
    msg = FakeMessage("35", chat_id=ADMIN)
    await bot2.bot2_wizard.on_text(FakeUpdate(uid=ADMIN, message=msg),
                                   FakeContext(bot))
    assert session["position_x"] == 35 and session["step"] == "custom_y"
    msg = FakeMessage("80%", chat_id=ADMIN)
    await bot2.bot2_wizard.on_text(FakeUpdate(uid=ADMIN, message=msg),
                                   FakeContext(bot))
    assert session["position_y"] == 80 and session["step"] == "size"
    msg = FakeMessage("12", chat_id=ADMIN)
    await bot2.bot2_wizard.on_text(FakeUpdate(uid=ADMIN, message=msg),
                                   FakeContext(bot))
    assert session["size_pct"] == 12 and session["step"] == "opacity"
    msg = FakeMessage("40", chat_id=ADMIN)
    await bot2.bot2_wizard.on_text(FakeUpdate(uid=ADMIN, message=msg),
                                   FakeContext(bot))
    assert session["opacity"] == 40 and session["step"] == "preview"


async def test_wizard_size_out_of_range_is_rejected():
    bot, _ = await start_wizard()
    session = bot2.bot2_wizard._sessions[ADMIN]
    session.update(step="size", file_id="M", kind="sticker",
                   position_x=0, position_y=0)
    msg = FakeMessage("0", chat_id=ADMIN)
    await bot2.bot2_wizard.on_text(FakeUpdate(uid=ADMIN, message=msg),
                                   FakeContext(bot))
    assert session["step"] == "size" and "1 to 100" in msg.replies[-1]


async def test_wizard_saves_exactly_the_documented_fields():
    bot, _ = await start_wizard()
    await bot2.bot2_wizard.on_media(
        FakeUpdate(uid=ADMIN, message=FakeMessage(sticker=sticker(), chat_id=ADMIN)),
        FakeContext(bot))
    for data in ("wm:pos:tl", "wm:size:40", "wm:op:50"):
        await bot2.bot2_wizard.on_callback(
            FakeUpdate(uid=ADMIN, query=FakeQuery(data, message=FakeMessage(chat_id=ADMIN))),
            FakeContext(bot))
    query = FakeQuery("wm:save", message=FakeMessage(chat_id=ADMIN))
    await bot2.bot2_wizard.on_callback(FakeUpdate(uid=ADMIN, query=query),
                                       FakeContext(bot))
    rows = await db.list_watermarks(db.BOT2_WATERMARKS)
    assert len(rows) == 1
    entry = rows[0]
    assert entry["file_id"] == "MARKSTICKER" and entry["kind"] == "sticker"
    assert (entry["position_x"], entry["position_y"]) == (0.0, 0.0)
    assert entry["size_pct"] == 40 and entry["opacity"] == 50
    assert entry["added_at"]
    assert not bot2.bot2_wizard.active(ADMIN)
    assert "saved" in query.message.replies[-1].lower()


async def test_each_wizard_run_adds_one_watermark():
    await add_mark()
    bot, _ = await start_wizard()
    await bot2.bot2_wizard.on_media(
        FakeUpdate(uid=ADMIN, message=FakeMessage(sticker=sticker(), chat_id=ADMIN)),
        FakeContext(bot))
    for data in ("wm:pos:c", "wm:size:30", "wm:op:100"):
        await bot2.bot2_wizard.on_callback(
            FakeUpdate(uid=ADMIN, query=FakeQuery(data, message=FakeMessage(chat_id=ADMIN))),
            FakeContext(bot))
    await bot2.bot2_wizard.on_callback(
        FakeUpdate(uid=ADMIN, query=FakeQuery("wm:save", message=FakeMessage(chat_id=ADMIN))),
        FakeContext(bot))
    assert len(await db.list_watermarks(db.BOT2_WATERMARKS)) == 2


async def test_wizard_cancel_leaves_nothing_behind():
    bot, _ = await start_wizard()
    query = FakeQuery("wm:cancel", message=FakeMessage(chat_id=ADMIN))
    await bot2.bot2_wizard.on_callback(FakeUpdate(uid=ADMIN, query=query),
                                       FakeContext(bot))
    assert not bot2.bot2_wizard.active(ADMIN)
    assert await db.list_watermarks(db.BOT2_WATERMARKS) == []


async def test_bot2_wizard_is_owner_only_but_answers_a_stranger():
    bot = FakeBot()
    update = FakeUpdate(uid=USER)
    await bot2.bot2_wizard.start(update, FakeContext(bot))
    assert "only by admins" in update.message.replies[-1]
    assert not bot2.bot2_wizard.active(USER)


async def test_bot1_wizard_gives_a_stranger_no_answer_at_all():
    bot = FakeBot()
    update = FakeUpdate(uid=USER)
    await bot1.bot1_wizard.start(update, FakeContext(bot))
    assert update.message.replies == []
    assert not bot1.bot1_wizard.active(USER)


async def test_bot1_hidden_commands_are_not_advertised():
    assert "setcustomwatermarks" not in admin.COMMANDS
    assert "listcustomwatermarks" not in admin.COMMANDS
    assert "customwatermarks" not in bot1.HELP_ADMIN
    assert "customwatermarks" not in bot1.HELP_USER


# ══════════════════════════════════════════════════════════════
#  3. the management list
# ══════════════════════════════════════════════════════════════
async def test_list_shows_position_size_opacity_and_actions():
    await add_mark(100.0, 100.0, 25.0, 75.0)
    bot = FakeBot()
    update = FakeUpdate(uid=ADMIN)
    await bot2.bot2_wizard.send_list(update, FakeContext(bot))
    text = update.message.replies[-1]
    assert "Bottom-Right" in text and "25% width" in text and "75% opacity" in text
    labels = [b.text for row in update.message.markups[-1].inline_keyboard
              for b in row]
    assert any("Preview #1" in label for label in labels)
    assert any("Delete #1" in label for label in labels)


async def test_list_delete_needs_confirmation():
    entry = await add_mark()
    bot = FakeBot()
    query = FakeQuery(f"wm:ldel:{entry['id']}", message=FakeMessage(chat_id=ADMIN))
    await bot2.bot2_wizard.on_callback(FakeUpdate(uid=ADMIN, query=query),
                                       FakeContext(bot))
    assert "Delete this watermark?" in query.message.edit_texts[-1]
    assert len(await db.list_watermarks(db.BOT2_WATERMARKS)) == 1  # not yet
    query = FakeQuery(f"wm:ldelok:{entry['id']}", message=FakeMessage(chat_id=ADMIN))
    await bot2.bot2_wizard.on_callback(FakeUpdate(uid=ADMIN, query=query),
                                       FakeContext(bot))
    assert await db.list_watermarks(db.BOT2_WATERMARKS) == []


async def test_list_preview_renders_on_the_last_posted_cover():
    await make_item(videos=(701,), posted=True)
    entry = await add_bot1_mark()
    bot = FakeBot(files={"PHOTO1": image_bytes((400, 300), (0, 0, 255, 255))})
    query = FakeQuery(f"wm:lpv:{entry['id']}", message=FakeMessage(chat_id=ADMIN))
    await bot1.bot1_wizard.on_callback(FakeUpdate(uid=ADMIN, query=query),
                                       FakeContext(bot))
    assert bot.photos, "the list preview must send a photo"
    assert "Preview" in bot.photos[-1][2]["caption"]


# ══════════════════════════════════════════════════════════════
#  4. Bot 2 delivery — the unchanged path
# ══════════════════════════════════════════════════════════════
async def test_without_storage_delivery_is_unchanged_per_file_copies():
    item = await make_item(videos=(701, 702), srts=(703,), docs=(704,))
    bot = FakeBot()
    delivered = await bot2._deliver_files(bot, USER, item)
    assert delivered == 4
    assert bot.albums == [] and bot.videos == []
    assert [c[2] for c in bot.copies] == [701, 702, 703, 704]


async def test_without_storage_docs_and_srts_stay_individual_copies():
    item = await make_item(videos=(), srts=(), docs=(704,))
    bot = FakeBot()
    assert await bot2._deliver_files(bot, USER, item) == 1
    assert [c[2] for c in bot.copies] == [704]


# ══════════════════════════════════════════════════════════════
#  5. Bot 2 delivery — albums + watermarked covers
# ══════════════════════════════════════════════════════════════
async def test_album_sends_all_videos_in_order_with_their_own_captions():
    item = await make_item(videos=(701, 702, 703))
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    assert await bot2._deliver_files(bot, USER, item) == 3
    assert len(bot.albums) == 1
    media, kwargs = bot.albums[0]
    assert [m.media for m in media] == ["VID701", "VID702", "VID703"]
    assert [m.type for m in media] == ["video", "video", "video"]
    # each video keeps its OWN caption, exactly like the copy_message path
    assert [m.caption for m in media] == ["v701", "v702", "v703"]
    assert kwargs["protect_content"] is False
    due = [d async for d in db._db.deletions.find({})]
    assert due and sorted(due[0]["message_ids"]) == [3000, 3001, 3002]


async def test_album_only_uses_the_storage_copy_once_per_video():
    item = await make_item(videos=(701, 702))
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    await bot2._deliver_files(bot, USER, item)
    assert [c[2] for c in bot.copies if c[0] == STORAGE] == [701, 702]
    bot2nd = FakeBot()
    await bot2._deliver_files(bot2nd, USER, item)
    assert [c for c in bot2nd.copies if c[0] == STORAGE] == []  # all cached
    assert len(bot2nd.albums) == 1


async def test_watermarked_album_carries_a_cover_per_video():
    await add_mark(0.0, 0.0, 25.0, 100.0)
    item = await make_item(videos=(701, 702))
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    await bot2._deliver_files(bot, USER, item)
    media, _ = bot.albums[0]
    assert all(m.cover and m.cover.startswith("PHOTOOUT") for m in media)
    covers = [d async for d in db._db.bot2_cover_cache.find({})]
    assert len(covers) == 2
    assert {c["watermark_id"] for c in covers}


async def test_cover_is_rendered_once_and_reused():
    await add_mark(0.0, 0.0, 25.0, 100.0)
    item = await make_item(videos=(701,))
    await db.set_storage_chat(STORAGE)
    first = FakeBot()
    await bot2._deliver_files(first, USER, item)
    uploads = [p for p in first.photos if p[0] == STORAGE]
    assert len(uploads) == 1                      # the cover was built once
    second = FakeBot()
    await bot2._deliver_files(second, USER, item)
    assert [p for p in second.photos if p[0] == STORAGE] == []   # reused
    assert second.videos[0]["cover"] == first.videos[0]["cover"]


async def test_single_video_uses_send_video_with_cover():
    await add_mark()
    item = await make_item(videos=(701,))
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    assert await bot2._deliver_files(bot, USER, item) == 1
    assert bot.albums == []
    assert bot.videos[0]["video"] == "VID701"
    assert bot.videos[0]["cover"].startswith("PHOTOOUT")
    assert bot.videos[0]["caption"] == "v701"


async def test_two_or_more_watermarks_pick_one_per_delivery():
    await add_mark(opacity=100.0, file_id="MARK1")
    await add_mark(opacity=50.0, file_id="MARK2")
    await add_bot1_mark(file_id="MARK3")
    item = await make_item(videos=(701, 702, 703))
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    await bot2._deliver_files(bot, USER, item)
    media, _ = bot.albums[0]
    assert len({m.cover for m in media}) == 3      # one cover each
    rows = [d async for d in db._db.bot2_cover_cache.find({})]
    assert len({r["watermark_id"] for r in rows}) == 1   # ONE mark per delivery
    assert not any(r["watermark_id"] == "MARK3" for r in rows)  # Bot 2 only


async def test_no_thumbnail_is_delivered_unwatermarked_and_logged(caplog):
    await add_mark()
    item = await make_item(videos=(701,))
    await db.set_storage_chat(STORAGE)
    bot = FakeBot(thumbnails=False)
    with caplog.at_level("INFO"):
        assert await bot2._deliver_files(bot, USER, item) == 1
    assert bot.videos[0].get("cover") is None
    assert any("no Telegram thumbnail" in r.getMessage() for r in caplog.records)


async def test_album_failure_falls_back_to_one_send_video_each():
    await add_mark()
    item = await make_item(videos=(701, 702))
    await db.set_storage_chat(STORAGE)
    bot = FakeBot(album_ok=False)
    assert await bot2._deliver_files(bot, USER, item) == 2
    assert bot.albums == []
    assert [v["video"] for v in bot.videos] == ["VID701", "VID702"]
    assert all(v.get("cover") for v in bot.videos)


async def test_send_video_failure_falls_back_to_copy_message():
    await add_mark()
    item = await make_item(videos=(701, 702))
    await db.set_storage_chat(STORAGE)
    bot = FakeBot(album_ok=False, video_ok=False)
    assert await bot2._deliver_files(bot, USER, item) == 2
    assert [c[2] for c in bot.copies if c[0] == USER] == [701, 702]


async def test_documents_and_subtitles_stay_individual_alongside_albums():
    item = await make_item(videos=(701, 702), srts=(703,), docs=(704,))
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    assert await bot2._deliver_files(bot, USER, item) == 4
    assert len(bot.albums) == 1
    assert [c[2] for c in bot.copies if c[0] == USER] == [703, 704]


async def test_a_video_without_a_caption_gets_no_caption_at_all():
    await make_item(videos=(701, 702))
    await db._db.files.update_one(
        {"file_id": "demo_f1"},
        {"$set": {"videos": [{"db_message_id": 701, "caption": ""},
                             {"db_message_id": 702, "caption": "second"}]}})
    item = await db.get_item_by_file_id("demo_f1")
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    await bot2._deliver_files(bot, USER, item)
    media = bot.albums[0][0]
    assert media[0].caption is None and media[1].caption == "second"


async def test_album_is_split_into_chunks_of_ten_in_order():
    item = await make_item(videos=tuple(range(801, 813)))
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    assert await bot2._deliver_files(bot, USER, item) == 12
    assert [len(a[0]) for a in bot.albums] == [10, 2]
    assert [m.media for m in bot.albums[0][0]] == [f"VID{n}" for n in range(801, 811)]
    assert [m.media for m in bot.albums[1][0]] == ["VID811", "VID812"]
    assert bot.albums[1][0][0].caption == "v811"   # the second album too


async def test_caption_rules_still_apply_to_every_album_item():
    item = await make_item(videos=(701, 702))
    await db.update_settings({"file_caption_extra": "grab it"})
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    await bot2._deliver_files(bot, USER, item)
    assert [m.caption for m in bot.albums[0][0]] == ["v701\ngrab it",
                                                    "v702\ngrab it"]


async def test_storage_chat_command_persists_and_verifies():
    await seed_globals()
    bot = FakeBot()
    update = FakeUpdate(uid=ADMIN, text="/storage -100777")
    await bot2.cmd_storage(update, FakeContext(bot, args=["-100777"]))
    assert await db.get_storage_chat() == STORAGE
    assert "Storage chat linked" in update.message.replies[-1]


async def test_storage_chat_command_rejects_a_chat_it_cannot_post_in():
    await seed_globals()

    class NoPostBot(FakeBot):
        async def send_message(self, chat_id, text, **kw):
            raise RuntimeError("forbidden")

    update = FakeUpdate(uid=ADMIN, text="/storage -100777")
    await bot2.cmd_storage(update, FakeContext(NoPostBot(), args=["-100777"]))
    assert await db.get_storage_chat() is None
    assert "cannot post" in update.message.replies[-1]


async def test_storage_chat_command_reads_a_forwarded_message():
    await seed_globals()
    bot = FakeBot()
    message = FakeMessage(chat_id=ADMIN)
    message.forward_origin = NS(chat=NS(id=STORAGE))
    update = FakeUpdate(uid=ADMIN, message=message)
    await bot2.cmd_storage(update, FakeContext(bot, args=[]))
    assert await db.get_storage_chat() == STORAGE


# ══════════════════════════════════════════════════════════════
#  6. Bot 1 — watermarked channel-post covers
# ══════════════════════════════════════════════════════════════
async def post_cover(bot, item=None):
    item = item or await make_item(videos=(701,))
    markup = bot1.build_post_markup("https://t.me/x", 1, [])
    return await bot1._post_cover(bot, -1001, -1002, item, markup)


def is_upload(photo):
    from telegram import InputFile
    return isinstance(photo, InputFile)


async def test_bot1_without_watermarks_posts_the_cover_as_is():
    bot = FakeBot()
    await post_cover(bot)
    assert bot.photos
    chat_id, photo, kwargs = bot.photos[-1]
    assert photo == "PHOTO1" and not is_upload(photo)
    assert kwargs["has_spoiler"] is True


async def test_bot1_applies_one_watermark_and_caches_the_upload():
    await add_bot1_mark()
    bot = FakeBot(files={"PHOTO1": image_bytes((400, 300), (0, 0, 255, 255))})
    await post_cover(bot)
    chat_id, photo, kwargs = bot.photos[-1]
    assert is_upload(photo) and kwargs["has_spoiler"] is True
    assert kwargs["caption_entities"]
    cached = await db.cover_cache_get("bot1", None, 1,
                                      (await db.list_watermarks(db.BOT1_WATERMARKS))[0]["id"])
    assert cached == "PHOTOOUT1"
    # a repost re-uses the cached file_id instead of uploading again
    bot2nd = FakeBot()
    await post_cover(bot2nd)
    assert bot2nd.photos[-1][1] == "PHOTOOUT1"
    assert not is_upload(bot2nd.photos[-1][1])


async def test_bot1_falls_back_to_the_plain_cover_when_the_mark_fails():
    await add_bot1_mark(file_id="MARKBROKEN")
    bot = FakeBot(files={"PHOTO1": image_bytes((400, 300), (0, 0, 255, 255))})

    async def broken(file_id):
        raise RuntimeError("gone")

    bot.get_file = broken
    await post_cover(bot)
    # the copy_message path (no downloadable cover file_id) still posts
    assert bot.copies and bot.copies[-1][2] == 1


async def test_bot1_random_pick_with_two_marks():
    first = await add_bot1_mark(file_id="MARK1")
    second = await add_bot1_mark(file_id="MARK2")
    bot = FakeBot(files={"PHOTO1": image_bytes((400, 300), (0, 0, 255, 255))})
    await post_cover(bot)
    rows = [d async for d in db._db.bot1_cover_cache.find({})]
    assert len(rows) == 1
    assert rows[0]["watermark_id"] in {first["id"], second["id"]}


async def test_bot1_keeps_the_styled_buttons_on_a_watermarked_cover():
    await add_bot1_mark()
    bot = FakeBot(files={"PHOTO1": image_bytes((400, 300), (0, 0, 255, 255))})
    item = await make_item(videos=(701,))
    markup = bot1.build_post_markup("https://t.me/x", 1, [])
    await bot1._post_cover(bot, -1001, -1002, item, markup, styled=True)
    assert bot.photos[-1][2]["api_kwargs"]["reply_markup"]


# ══════════════════════════════════════════════════════════════
#  7. wiring + edge cases
# ══════════════════════════════════════════════════════════════
async def test_wizard_refuses_to_start_without_a_storage_chat():
    await seed_globals()
    bot = FakeBot()
    update = FakeUpdate(uid=ADMIN)
    await bot2.bot2_wizard.start(update, FakeContext(bot))
    assert "/storage" in update.message.replies[-1]
    assert not bot2.bot2_wizard.active(ADMIN)


async def test_storage_off_clears_the_chat_and_restores_todays_behaviour():
    await make_item(videos=(701, 702))
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    update = FakeUpdate(uid=ADMIN, text="/storage off")
    await bot2.cmd_storage(update, FakeContext(bot, args=["off"]))
    assert await db.get_storage_chat() is None
    assert "cleared" in update.message.replies[-1].lower()
    item = await make_item(videos=(701, 702))
    bot = FakeBot()
    await bot2._deliver_files(bot, USER, item)
    assert bot.albums == [] and [c[2] for c in bot.copies] == [701, 702]


async def test_protect_content_is_kept_for_albums():
    item = await make_item(videos=(701, 702))
    await db.update_category("demo", {"protect_content": True})
    await db.set_storage_chat(STORAGE)
    bot = FakeBot()
    await bot2._deliver_files(bot, USER, item)
    assert bot.albums[0][1]["protect_content"] is True


def test_hidden_bot1_commands_are_registered_but_never_in_the_menu():
    app = bot1.build_bot1()
    names = set()
    for handler in app.handlers[0]:
        commands = getattr(handler, "commands", None)
        if commands:
            names.update(commands)
    assert {"setcustomwatermarks", "listcustomwatermarks"} <= names
    # ... and they are absent from everything a menu is built from
    assert "setcustomwatermarks" not in admin.COMMANDS
    assert "setcustomwatermarks" not in bot1.HELP_ADMIN
    assert "setcustomwatermarks" not in bot1.HELP_USER


async def test_delivery_of_a_coverless_item_still_works():
    item = await make_item(videos=(701,), cover_file_id=None)
    bot = FakeBot()
    await bot2._deliver_files(bot, USER, item)
    assert [c[2] for c in bot.copies] == [701]
