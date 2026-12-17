"""v5.0 — the watermark engine shared by Bot 1 (post covers) and Bot 2 (video
covers).

Two halves, deliberately kept apart:

* **Rendering** — :func:`render` composites a watermark image onto a base image
  with Pillow. Position is a percentage of the *free* space (so 0 % is the
  edge and 100 % the opposite edge and the mark can never leave the image),
  size is a percentage of the base width with the height kept proportional,
  opacity is applied to the mark's own alpha channel. Pure function: no
  network, no database, directly unit-tested.
* **The wizard** — one :class:`WatermarkWizard` instance per bot drives the
  whole owner-only conversation (image/static sticker → position → size →
  opacity → live preview → save) and the management list (preview / delete
  with confirmation). A bot only supplies the handful of coroutines that talk
  to Telegram and Mongo, so Bot 1 and Bot 2 share ONE code path, one set of
  texts and one set of buttons.

Callback data lives in the ``wm:`` namespace in both bots — they are separate
bots, so the namespaces cannot collide.
"""
import logging
import random
from io import BytesIO

from PIL import Image

import utils

log = logging.getLogger("watermarks")


# ── geometry ──────────────────────────────────────────────────
# (callback key, button label, x %, y %) — x/y are the mark's top-left corner
# inside the free space (base size minus mark size).
POSITION_PRESETS = (
    ("tl", "↖ Top-Left", 0.0, 0.0),
    ("tr", "↗ Top-Right", 100.0, 0.0),
    ("bl", "↙ Bottom-Left", 0.0, 100.0),
    ("br", "↘ Bottom-Right", 100.0, 100.0),
    ("c", "◎ Center", 50.0, 50.0),
)
PRESET_XY = {key: (x, y) for key, _, x, y in POSITION_PRESETS}
PRESET_LABEL = {key: label for key, label, _, _ in POSITION_PRESETS}

SIZE_CHOICES = (10, 20, 30, 50)
OPACITY_CHOICES = (25, 50, 75, 100)

# Telegram photo/caption limits are not involved here; the JPEG stays well
# under the 10 MB photo limit for any realistic cover.
JPEG_QUALITY = 92


def clamp_pct(value, lo=0.0, hi=100.0) -> float:
    """Clamp any numeric input into [lo, hi]; unusable input becomes `lo`."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(lo)
    return max(float(lo), min(float(hi), number))


def describe_position(x_pct, y_pct) -> str:
    """'Top-Left (0%,0%)' for a preset, 'Custom (35%,80%)' otherwise."""
    x, y = clamp_pct(x_pct), clamp_pct(y_pct)
    for key, label, px, py in POSITION_PRESETS:
        if abs(x - px) < 0.01 and abs(y - py) < 0.01:
            return f"{label} ({x:g}%,{y:g}%)"
    return f"Custom ({x:g}%,{y:g}%)"


def describe(entry) -> str:
    """One-line human summary of a stored watermark document."""
    return (f"{describe_position(entry.get('position_x'), entry.get('position_y'))}"
            f" · {clamp_pct(entry.get('size_pct'), 1, 100):g}% width"
            f" · {clamp_pct(entry.get('opacity'), 1, 100):g}% opacity")


def _load(data):
    image = Image.open(BytesIO(data))
    image.load()
    return image


def render(base_bytes, mark_bytes, position_x, position_y, size_pct, opacity,
           quality=JPEG_QUALITY) -> bytes:
    """Composite `mark_bytes` onto `base_bytes`; returns JPEG bytes.

    Raises ValueError for unreadable images so callers can fall back to the
    unwatermarked original instead of breaking a post or a delivery.
    """
    try:
        base = _load(base_bytes).convert("RGBA")
        mark = _load(mark_bytes).convert("RGBA")
    except Exception as exc:  # Pillow: not an image / truncated data
        raise ValueError(f"unreadable image: {exc}") from exc
    width, height = base.size
    if width < 1 or height < 1 or mark.width < 1 or mark.height < 1:
        raise ValueError("empty image")
    # width: percentage of the base width, height kept proportional
    ratio = (width * clamp_pct(size_pct, 1, 100) / 100.0) / mark.width
    new_w = max(1, int(round(mark.width * ratio)))
    new_h = max(1, int(round(mark.height * ratio)))
    if new_h > height:  # a tall mark may never overflow the base
        ratio *= height / float(new_h)
        new_w = max(1, int(round(mark.width * ratio)))
        new_h = max(1, min(height, int(round(mark.height * ratio))))
    # resize - LANCZOS keeps sticker edges clean at small sizes
    size = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
    mark = mark.resize((new_w, new_h), size)
    factor = clamp_pct(opacity, 1, 100) / 100.0
    if factor < 1.0:
        mark.putalpha(mark.getchannel("A").point(
            lambda a, f=factor: int(round(a * f))))
    left = int(round((width - new_w) * clamp_pct(position_x) / 100.0))
    top = int(round((height - new_h) * clamp_pct(position_y) / 100.0))
    base.alpha_composite(mark, (max(0, left), max(0, top)))
    out = BytesIO()
    base.convert("RGB").save(out, "JPEG", quality=quality)
    return out.getvalue()


def pick(entries, rng=None):
    """The watermark to apply for ONE post/delivery: None, the only one, or a
    random one when several are saved (2+ → random per delivery)."""
    entries = list(entries or [])
    if not entries:
        return None
    if len(entries) == 1:
        return entries[0]
    return (rng or random).choice(entries)


# ── the wizard ────────────────────────────────────────────────
class WatermarkSourceError(Exception):
    """No base image to preview on right now (the message is shown verbatim)."""


class WatermarkWizard:
    """Owner-only watermark wizard + manager for ONE bot.

    The bot supplies:
      preview_source(bot, chat_id) -> bytes   base image to preview on
      mark_bytes(bot, file_id)     -> bytes   the stored mark image
      save_mark(data)              -> dict    persist one watermark
      list_marks()                 -> list[dict]
      get_mark(mark_id)            -> dict | None
      delete_mark(mark_id)         -> bool
    and optionally `ready(bot)` returning (ok, message) to block the wizard
    until the bot can actually produce covers (Bot 2 needs its /storage chat).
    """

    PREFIX = "wm"

    def __init__(self, *, label, preview_hint, command, save_mark, list_marks,
                 get_mark, delete_mark, preview_source, mark_bytes, ready=None,
                 silent_denied=False):
        self.label = label
        self.command = command
        self.preview_hint = preview_hint
        self._save = save_mark
        self._list = list_marks
        self._get = get_mark
        self._delete = delete_mark
        self._preview_source = preview_source
        self._mark_bytes = mark_bytes
        self._ready = ready
        self.silent_denied = silent_denied
        self._sessions = {}

    # ── session plumbing ─────────────────────────────────────
    def active(self, user_id) -> bool:
        return user_id in self._sessions

    def clear(self, user_id):
        self._sessions.pop(user_id, None)

    def _new_session(self):
        return {"step": "media", "file_id": None, "kind": None,
                "position_x": None, "position_y": None,
                "size_pct": 30.0, "opacity": 100.0}

    # ── keyboards ────────────────────────────────────────────
    @staticmethod
    def _kb(rows):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(text, callback_data=data) for text, data in row]
            for row in rows])

    def _position_kb(self):
        rows = []
        # two presets per row, then Center, then the custom option
        row = []
        for key, label, _, _ in POSITION_PRESETS:
            row.append((label, f"wm:pos:{key}"))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        rows.append([("🎯 Custom X/Y", "wm:pos:custom")])
        rows.append([("✖️ Cancel", "wm:cancel")])
        return self._kb(rows)

    def _size_kb(self):
        rows = [[(f"{pct}%", f"wm:size:{pct}") for pct in SIZE_CHOICES[:2]],
                [(f"{pct}%", f"wm:size:{pct}") for pct in SIZE_CHOICES[2:]],
                [("✍️ Custom size", "wm:size:custom")],
                [("✖️ Cancel", "wm:cancel")]]
        return self._kb(rows)

    def _opacity_kb(self):
        rows = [[(f"{pct}%", f"wm:op:{pct}") for pct in OPACITY_CHOICES[:2]],
                [(f"{pct}%", f"wm:op:{pct}") for pct in OPACITY_CHOICES[2:]],
                [("✍️ Custom opacity", "wm:op:custom")],
                [("✖️ Cancel", "wm:cancel")]]
        return self._kb(rows)

    def _preview_kb(self):
        return self._kb([[("💾 Save", "wm:save"), ("🔄 Start Over", "wm:restart")],
                         [("✖️ Cancel", "wm:cancel")]])

    def _custom_kb(self):
        return self._kb([[("✖️ Cancel", "wm:cancel")]])

    # ── guards ───────────────────────────────────────────────
    async def _allowed(self, update) -> bool:
        user = update.effective_user
        if user and await utils.is_admin(user.id):
            return True
        if not self.silent_denied:
            # a Bot 2 admin command answers like every other admin command
            message = update.effective_message
            if message:
                await message.reply_text(
                    "⛔ This command can be used only by admins.")
        return False

    async def _ready_now(self, bot):
        if self._ready is None:
            return True, ""
        try:
            return await self._ready(bot)
        except Exception as exc:  # never crash on a settings hiccup
            log.warning("watermark readiness check failed: %s", exc)
            return False, "⚠️ I could not check my settings just now — try again."

    # ── entry point: /setwatermark · /setcustomwatermarks ────
    async def start(self, update, context):
        if not await self._allowed(update):
            return
        user = update.effective_user
        ok, why = await self._ready_now(context.bot)
        if not ok:
            await update.message.reply_text(why)
            return
        self._sessions[user.id] = self._new_session()
        await update.message.reply_text(
            f"✳️ <b>New {self.label}</b> — step 1 of 5\n\n"
            "Send me the image or the <b>static</b> sticker you want to use "
            "as the watermark.\n\n"
            "• a photo, an image file (JPEG/PNG/WEBP) or a static sticker\n"
            "• animated and video stickers cannot be used — send a still one\n\n"
            "<i>Nothing is saved until you tap 💾 Save at the preview.</i>",
            parse_mode="HTML")

    # ── step 1: the image / sticker ──────────────────────────
    async def on_media(self, update, context) -> bool:
        """MessageHandler for photos/documents/stickers. True when handled."""
        user = update.effective_user
        if not user or not self.active(user.id):
            return False
        if not await self._allowed(update):
            self.clear(user.id)
            return True
        session = self._sessions[user.id]
        message = update.message
        if session["step"] != "media":
            await message.reply_text(
                "Use the buttons above to continue — or /cancel to start over.")
            return True
        sticker = getattr(message, "sticker", None)
        if sticker is not None:
            if getattr(sticker, "is_animated", False):
                await message.reply_text(
                    "❌ Animated stickers cannot be used as a watermark — "
                    "the mark must be a still image.\n"
                    "Send a <b>static</b> sticker or an image instead.",
                    parse_mode="HTML")
                return True
            if getattr(sticker, "is_video", False):
                await message.reply_text(
                    "❌ Video stickers cannot be used as a watermark — "
                    "the mark must be a still image.\n"
                    "Send a <b>static</b> sticker or an image instead.",
                    parse_mode="HTML")
                return True
            session.update(file_id=sticker.file_id, kind="sticker", step="position")
            await message.reply_text(
                "✅ Sticker received — it is step 2 of 5.\n\n"
                "<b>Where should the watermark sit?</b>",
                parse_mode="HTML", reply_markup=self._position_kb())
            return True
        photos = getattr(message, "photo", None) or []
        if photos:
            session.update(file_id=photos[-1].file_id, kind="photo",
                           step="position")
            await message.reply_text(
                "✅ Image received — step 2 of 5.\n\n"
                "<b>Where should the watermark sit?</b>",
                parse_mode="HTML", reply_markup=self._position_kb())
            return True
        document = getattr(message, "document", None)
        if document is not None:
            mime = (getattr(document, "mime_type", None) or "").lower()
            if mime == "image/gif":
                await message.reply_text(
                    "❌ Animated GIFs cannot be used — send a still image "
                    "(JPEG/PNG/WEBP) or a static sticker.")
                return True
            if not mime.startswith("image/"):
                await message.reply_text(
                    "❌ That file is not an image. Send a JPEG/PNG/WEBP image "
                    "or a static sticker.")
                return True
            session.update(file_id=document.file_id, kind="image",
                           step="position")
            await message.reply_text(
                "✅ Image received — step 2 of 5.\n\n"
                "<b>Where should the watermark sit?</b>",
                parse_mode="HTML", reply_markup=self._position_kb())
            return True
        await message.reply_text(
            "Please send the image itself (photo, image file) or a static "
            "sticker — or /cancel.")
        return True

    # ── typed answers: custom X/Y, size, opacity ─────────────
    async def on_text(self, update, context) -> bool:
        """MessageHandler for plain text. True when handled (session active)."""
        user = update.effective_user
        if not user or not self.active(user.id):
            return False
        session = self._sessions[user.id]
        text = (update.message.text or "").strip()
        low = text.lower()
        if low in ("/cancel", "cancel"):
            self.clear(user.id)
            await update.message.reply_text(
                "✖️ Cancelled — nothing was saved.")
            return True
        if not await self._allowed(update):
            self.clear(user.id)
            return True
        if text.startswith("/"):
            # another command: let its own handler do the work, keep the
            # wizard open so the admin can continue afterwards
            return True
        step = session["step"]
        if step == "custom_x":
            value = _parse_number(text)
            if value is None:
                await update.message.reply_text(
                    "❌ Send X as a number between 0 and 100 "
                    "(0 % = left edge, 100 % = right edge).")
                return True
            session["position_x"] = clamp_pct(value)
            session["step"] = "custom_y"
            await update.message.reply_text(
                f"✅ X = {session['position_x']:g}%\n\n"
                "Now send <b>Y</b> — 0 % is the top edge, 100 % the bottom "
                "edge (0-100).", parse_mode="HTML")
            return True
        if step == "custom_y":
            value = _parse_number(text)
            if value is None:
                await update.message.reply_text(
                    "❌ Send Y as a number between 0 and 100 "
                    "(0 % = top, 100 % = bottom).")
                return True
            session["position_y"] = clamp_pct(value)
            await self._ask_size(update.message, session)
            return True
        if step == "size":
            value = _parse_number(text)
            if value is None or not 1 <= value <= 100:
                await update.message.reply_text(
                    "❌ Send the size as a number from 1 to 100 "
                    "(percentage of the image width).")
                return True
            session["size_pct"] = clamp_pct(value, 1, 100)
            await self._ask_opacity(update.message, session)
            return True
        if step in ("opacity", "custom_opacity"):
            # the opacity buttons and a typed number are the same answer
            value = _parse_number(text)
            if value is None or not 1 <= value <= 100:
                await update.message.reply_text(
                    "❌ Send the opacity as a number from 1 to 100 "
                    "(100 = fully visible, 25 = very faint).")
                return True
            session["opacity"] = clamp_pct(value, 1, 100)
            await self._send_preview(update, context, session)
            return True
        if step == "media":
            await update.message.reply_text(
                "Send the image or a static sticker first — or /cancel.")
            return True
        await update.message.reply_text(
            "Use the buttons above to continue — or /cancel to start over.")
        return True

    async def _ask_size(self, message, session):
        await message.reply_text(
            "Step 3 of 5 — <b>size</b>\n\n"
            "How wide should the watermark be, in % of the image width? "
            "(1-100, height follows automatically)\n\n"
            "Tap a value or type your own number.",
            parse_mode="HTML", reply_markup=self._size_kb())
        session["step"] = "size"

    async def _ask_opacity(self, message, session):
        session["step"] = "opacity"
        await message.reply_text(
            "Step 4 of 5 — <b>opacity</b>\n\n"
            "How visible should the watermark be?\n\n"
            "Tap a value or type your own number (1-100).",
            parse_mode="HTML", reply_markup=self._opacity_kb())

    # ── step 5: preview ──────────────────────────────────────
    async def _send_preview(self, update, context, session):
        chat_id = update.effective_chat.id
        try:
            base = await self._preview_source(context.bot, chat_id)
        except WatermarkSourceError as exc:
            await context.bot.send_message(chat_id, f"⚠️ {exc}")
            return
        except Exception as exc:
            log.warning("watermark preview source failed: %s", exc)
            await context.bot.send_message(
                chat_id, "⚠️ I could not build a preview just now. "
                         "Try again in a moment.")
            return
        try:
            mark = await self._mark_bytes(context.bot, session["file_id"])
            image = render(base, mark, session["position_x"],
                           session["position_y"], session["size_pct"],
                           session["opacity"])
        except Exception as exc:
            log.warning("watermark preview render failed: %s", exc)
            await context.bot.send_message(
                chat_id,
                "⚠️ I could not apply that image as a watermark. "
                "Send it again — a PNG still image works best.")
            return
        session["step"] = "preview"
        await context.bot.send_photo(
            chat_id, photo=BytesIO(image),
            caption=(f"✳️ <b>Preview</b> — step 5 of 5\n\n"
                     f"{describe(session)}\n\n"
                     f"<i>Shown on {self.preview_hint}.</i>\n"
                     "Save it, start over, or cancel."),
            parse_mode="HTML", reply_markup=self._preview_kb())

    async def _save_session(self, update, context, session):
        user = update.effective_user
        data = {"file_id": session["file_id"], "kind": session["kind"],
                "position_x": round(float(session["position_x"]), 2),
                "position_y": round(float(session["position_y"]), 2),
                "size_pct": round(float(session["size_pct"]), 2),
                "opacity": round(float(session["opacity"]), 2)}
        try:
            entry = await self._save(data)
        except Exception as exc:
            log.error("watermark save failed: %s", exc)
            await update.callback_query.message.reply_text(
                "⚠️ Could not save that watermark. Nothing was stored — "
                "try again.")
            return
        self.clear(user.id)
        total = len(await self._list())
        await update.callback_query.message.reply_text(
            f"✅ <b>Watermark saved</b> — {describe(entry)}\n\n"
            f"You now have {total} watermark(s). "
            + ("New posts/deliveries pick one at random."
               if total > 1 else "It will be applied automatically."),
            parse_mode="HTML")

    # ── callbacks ────────────────────────────────────────────
    async def on_callback(self, update, context) -> bool:
        query = update.callback_query
        data = query.data or ""
        if not data.startswith("wm:"):
            return False
        user = query.from_user
        action, _, arg = data[3:].partition(":")
        if not await self._allowed(update):
            self.clear(user.id)
            await query.answer("Not available.", show_alert=False)
            return True
        session = self._sessions.get(user.id)
        if action == "cancel":
            self.clear(user.id)
            await query.answer("Cancelled")
            await query.edit_message_text("✖️ Cancelled — nothing was saved.")
            return True
        if action == "restart":
            self.clear(user.id)
            await self.start_from_query(update, context)
            return True
        if action == "pos":
            if not session:
                await query.answer("This wizard is closed — start again.",
                                   show_alert=True)
                return True
            if arg == "custom":
                session["step"] = "custom_x"
                await query.answer()
                await query.edit_message_text(
                    "🎯 <b>Custom position</b>\n\n"
                    "Send <b>X</b> — 0 % = left edge, 100 % = right edge "
                    "(0-100).\nThen I'll ask for Y.",
                    parse_mode="HTML", reply_markup=self._custom_kb())
                return True
            if arg not in PRESET_XY:
                await query.answer()
                return True
            session["position_x"], session["position_y"] = PRESET_XY[arg]
            await query.answer(PRESET_LABEL[arg])
            await query.edit_message_text(
                f"✅ Position: <b>{describe_position(*PRESET_XY[arg])}</b>\n\n"
                "Step 3 of 5 — <b>size</b>\n"
                "How wide should the watermark be, in % of the image width? "
                "(1-100)\n\nTap a value or type your own number.",
                parse_mode="HTML", reply_markup=self._size_kb())
            session["step"] = "size"
            return True
        if action == "size":
            if not session:
                await query.answer("This wizard is closed — start again.",
                                   show_alert=True)
                return True
            if arg == "custom":
                # the "size" step already accepts a typed number
                session["step"] = "size"
                await query.answer()
                await query.edit_message_text(
                    "✍️ Send the size as a number from 1 to 100 "
                    "(% of the image width).", reply_markup=self._custom_kb())
                return True
            value = _parse_number(arg)
            if value is None:
                await query.answer()
                return True
            session["size_pct"] = clamp_pct(value, 1, 100)
            await query.answer(f"{session['size_pct']:g}%")
            await query.edit_message_text(
                f"✅ Size: <b>{session['size_pct']:g}%</b> of the width\n\n"
                "Step 4 of 5 — <b>opacity</b>\n"
                "Tap a value or type your own number (1-100).",
                parse_mode="HTML", reply_markup=self._opacity_kb())
            session["step"] = "opacity"
            return True
        if action == "op":
            if not session:
                await query.answer("This wizard is closed — start again.",
                                   show_alert=True)
                return True
            if arg == "custom":
                session["step"] = "custom_opacity"
                await query.answer()
                await query.edit_message_text(
                    "✍️ Send the opacity as a number from 1 to 100 "
                    "(100 = fully visible).", reply_markup=self._custom_kb())
                return True
            value = _parse_number(arg)
            if value is None:
                await query.answer()
                return True
            session["opacity"] = clamp_pct(value, 1, 100)
            await query.answer(f"{session['opacity']:g}%")
            await self._send_preview(update, context, session)
            return True
        if action == "save":
            if not session:
                await query.answer("This wizard is closed — start again.",
                                   show_alert=True)
                return True
            if session["step"] != "preview":
                await query.answer("Finish the preview steps first.",
                                   show_alert=True)
                return True
            await query.answer("Saving…")
            await self._save_session(update, context, session)
            return True
        if action in ("lpv", "ldel", "ldelok", "ldelno", "new"):
            return await self._list_callback(update, context, action, arg)
        await query.answer()
        return True

    async def start_from_query(self, update, context):
        """'Start Over' — only the conversation, no second command needed."""
        ok, why = await self._ready_now(context.bot)
        if not ok:
            await update.callback_query.edit_message_text(why)
            return
        self._sessions[update.effective_user.id] = self._new_session()
        await update.callback_query.edit_message_text(
            f"🔄 Starting over.\n\n"
            f"<b>New {self.label}</b> — step 1 of 5\n\n"
            "Send me the image or the <b>static</b> sticker you want to use.",
            parse_mode="HTML")

    # ── the saved list ───────────────────────────────────────
    async def send_list(self, update, context):
        if not await self._allowed(update):
            return
        entries = await self._list()
        if not entries:
            await update.message.reply_text(
                f"✳️ No {self.label} yet.\n\n"
                f"Create one with /{self._command_name()}.", parse_mode="HTML")
            return
        rows = []
        for number, entry in enumerate(entries, 1):
            rows.append([(f"👁 Preview #{number}", f"wm:lpv:{entry['id']}"),
                         (f"🗑 Delete #{number}", f"wm:ldel:{entry['id']}")])
        rows.append([("➕ Add watermark", "wm:new")])
        await update.message.reply_text(
            f"✳️ <b>{self.label}s</b> — {len(entries)} saved\n"
            + ("Each post/delivery picks one at random."
               if len(entries) > 1 else "It is applied automatically.")
            + "\n\n" + self.list_lines(entries),
            parse_mode="HTML", reply_markup=self._kb(rows))

    @staticmethod
    def list_lines(entries) -> str:
        return "\n".join(f"<b>{n}</b> · {describe(e)}"
                         for n, e in enumerate(entries, 1))

    def _command_name(self):
        return self.command

    async def _list_callback(self, update, context, action, arg):
        query = update.callback_query
        entry = await self._get(arg) if arg else None
        if action == "new":
            await query.answer()
            self._sessions[query.from_user.id] = self._new_session()
            await query.edit_message_text(
                f"<b>New {self.label}</b> — step 1 of 5\n\n"
                "Send me the image or the <b>static</b> sticker you want to "
                "use as the watermark.",
                parse_mode="HTML")
            return True
        if entry is None:
            await query.answer("That watermark is gone — list refreshed.",
                               show_alert=True)
            return True
        if action == "lpv":
            await query.answer("Rendering…")
            chat_id = query.message.chat_id
            try:
                base = await self._preview_source(context.bot, chat_id)
                mark = await self._mark_bytes(context.bot, entry["file_id"])
                image = render(base, mark, entry.get("position_x"),
                               entry.get("position_y"), entry.get("size_pct"),
                               entry.get("opacity"))
            except WatermarkSourceError as exc:
                await context.bot.send_message(chat_id, f"⚠️ {exc}")
                return True
            except Exception as exc:
                log.warning("watermark list preview failed: %s", exc)
                await context.bot.send_message(
                    chat_id, "⚠️ I could not render that preview.")
                return True
            await context.bot.send_photo(
                chat_id, photo=BytesIO(image),
                caption=(f"👁 <b>Preview</b>\n{describe(entry)}\n"
                         f"<i>Shown on {self.preview_hint}.</i>"),
                parse_mode="HTML")
            return True
        if action == "ldel":
            await query.answer()
            await query.edit_message_text(
                f"🗑 <b>Delete this watermark?</b>\n\n{describe(entry)}\n\n"
                "Posts and deliveries will use the remaining ones — "
                "or none when this is the last.",
                parse_mode="HTML",
                reply_markup=self._kb([
                    [("✅ Yes, delete it", f"wm:ldelok:{arg}"),
                     ("✖️ Keep it", "wm:ldelno")]]))
            return True
        if action == "ldelok":
            await self._delete(arg)
            await query.answer("Deleted")
            entries = await self._list()
            await query.edit_message_text(
                "🗑 Watermark deleted.\n\n"
                + (self.list_lines(entries) if entries
                   else f"No {self.label} left — posts use the plain cover."),
                parse_mode="HTML")
            return True
        if action == "ldelno":
            await query.answer("Kept")
            entries = await self._list()
            await query.edit_message_text(
                f"✳️ <b>{self.label}s</b> — {len(entries)} saved\n\n"
                + self.list_lines(entries), parse_mode="HTML")
            return True
        await query.answer()
        return True


def _parse_number(text):
    """Accept '35', '35.5', '35%' — returns float or None."""
    raw = str(text or "").strip().replace("%", "").replace(",", ".").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None
