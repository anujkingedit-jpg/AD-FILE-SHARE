"""Bot 2 — the File Delivery bot.

* Handles /start deliver_<file_id>_<token> deep links from Bot 1.
* Validates the short-lived, single-use, user-bound token.
* Copies the video from the Database Channel straight to the user via
  copy_message (server-side, so large files and the 20 MB download limit
  are both irrelevant, and the source chat is never exposed).
* Queues the delivered messages for auto-deletion (restart-safe queue).

v4.7: Bot 2 enforces its OWN force-subscribe gate (the same /setforcesub
channel list Bot 1 manages — a user must satisfy it in BOTH bots), delivers
every video + subtitle through paced, server-side copy_message calls,
and carries its own /broadcast + /checkram admin commands.
"""
import asyncio
import logging
import re
from io import BytesIO

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup,
                      InputMediaVideo, Update)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
import db
import force_sub
import watermarks


async def _ban_msg():
    """Custom ban message (v3.5 /banmessage), else the default."""
    return (await db.get_settings()).get("ban_message") or \
        "🚫 You are banned from using this bot."

from utils import admin_only, format_ram_report, human_duration, parse_duration

log = logging.getLogger("bot2")


# ══════════════════════════════════════════════════════════════
#  v4.7: BROADCAST (same UX as Bot 1; audience = Bot 2 starters)
# ══════════════════════════════════════════════════════════════
_BROADCAST_PENDING = {}


@admin_only
async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    target = msg.reply_to_message
    if target is None and not msg.text.partition(" ")[2].strip():
        await update.message.reply_text(
            "Usage: reply to any message with /broadcast to forward it to "
            "all Bot 2 users — or /broadcast <text>.\n"
            "The bot then asks after how long the broadcast should be "
            "deleted from users.")
        return
    if target is not None:
        _BROADCAST_PENDING[update.effective_user.id] = {
            "mode": "forward", "chat_id": msg.chat_id,
            "message_id": target.message_id}
    else:
        _BROADCAST_PENDING[update.effective_user.id] = {
            "mode": "copy", "chat_id": msg.chat_id,
            "message_id": msg.message_id}
    await update.message.reply_text(
        "⏳ After how many hours or minutes should this broadcast message be "
        "deleted from users?\n\n"
        "Reply with e.g. <code>2h</code>, <code>30m</code>, <code>1h 2m</code> "
        "— or <code>never</code> to keep it forever.\n"
        "Send /cancel to abort.",
        parse_mode="HTML")


async def _run_broadcast(bot, job):
    """Paced (~0.35 s apart) + 429 retry_after honoured per user (3 attempts)."""
    ids = await db.all_user_ids_for("bot2")
    total = len(ids)
    pace = 0.35
    sent = failed = 0
    delivered = {}
    for i, uid in enumerate(ids):
        ok = False
        for attempt in range(3):
            try:
                if job["mode"] == "forward":
                    m = await bot.forward_message(
                        chat_id=uid, from_chat_id=job["chat_id"],
                        message_id=job["message_id"])
                else:
                    m = await bot.copy_message(
                        chat_id=uid, from_chat_id=job["chat_id"],
                        message_id=job["message_id"])
                ok = True
                mid = getattr(m, "message_id", None)
                if mid:
                    delivered.setdefault(uid, []).append(mid)
                break
            except Exception as exc:
                wait = getattr(exc, "retry_after", None)
                if wait is not None:
                    log.info("bot2 broadcast 429: retry user %s after %ss",
                             uid, wait)
                    await asyncio.sleep(min(float(wait) + 1.0, 30.0))
                    continue
                log.debug("bot2 broadcast to %s failed permanently: %s",
                          uid, exc)
                break
        if ok:
            sent += 1
        else:
            failed += 1
        await asyncio.sleep(pace)
        if total > 100 and i and i % 100 == 0:
            log.info("bot2 broadcast progress: %d/%d (sent=%d failed=%d)",
                     i, total, sent, failed)
    return sent, failed, delivered


async def broadcast_pending_reply(update: Update,
                                  context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    job = _BROADCAST_PENDING.get(user.id)
    if not job:
        return
    from utils import is_admin
    if not await is_admin(user.id):
        return
    text = (update.message.text or "").strip()
    if text.lower() in ("/cancel", "cancel"):
        _BROADCAST_PENDING.pop(user.id, None)
        await update.message.reply_text(
            "✖️ Broadcast cancelled — nothing was sent.")
        return
    seconds = parse_duration(text)
    if seconds is None:
        await update.message.reply_text(
            "⚠️ Could not understand that time. Try <code>2h</code>, "
            "<code>30m</code>, <code>1h 2m</code> — or <code>never</code>.",
            parse_mode="HTML")
        return
    _BROADCAST_PENDING.pop(user.id, None)
    _ids_n = len(await db.all_user_ids_for("bot2"))
    await update.message.reply_text(
        f"📣 Broadcasting to {_ids_n} Bot 2 users… "
        f"(~{_ids_n * 0.35 / 60:.0f} min — paced so EVERY user receives it. "
        "You can keep using the bot meanwhile; I'll report when done.)")
    sent, failed, delivered = await _run_broadcast(context.bot, job)
    if seconds > 0 and delivered:
        delete_at = db.now() + seconds
        for uid, mids in delivered.items():
            await db.add_deletion(uid, mids, delete_at, bot="bot2")
        tail = (f"🗑 Auto-delete scheduled — the broadcast disappears from "
                f"every user in {human_duration(seconds)}.")
    elif seconds > 0:
        tail = "⚠️ Nothing was delivered, so no auto-delete was scheduled."
    else:
        tail = "📌 Kept forever — this broadcast will NOT be auto-deleted."
    await update.message.reply_text(
        f"✅ Done. Sent: {sent} · Failed: {failed}\n{tail}")


@admin_only
async def cmd_checkram(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(format_ram_report(), parse_mode="HTML")



# ══════════════════════════════════════════════════════════════
#  v4.7: FORCE-SUBSCRIBE GATE (Bot 2's own — same list as Bot 1)
# ══════════════════════════════════════════════════════════════
async def _channel_link(bot, channel_id):
    """Best-effort public link for a channel."""
    try:
        chat = await bot.get_chat(channel_id)
        if getattr(chat, "username", None):
            return f"https://t.me/{chat.username}"
    except Exception:
        pass
    try:
        return await bot.export_chat_invite_link(channel_id)
    except Exception:
        return None


async def _is_member(bot, channel_id, user_id):
    """True/False for a definitive answer, None when the check itself failed."""
    try:
        member = await bot.get_chat_member(chat_id=channel_id, user_id=user_id)
        if member.status == "restricted":
            return bool(getattr(member, "is_member", False))
        return member.status in ("member", "administrator", "creator")
    except Exception as exc:
        log.warning("bot2 get_chat_member failed for %s: %s", channel_id, exc)
        return None


async def missing_force_sub(bot, user_id, category=None):
    return await force_sub.missing_channels(
        bot, user_id, category, member_check=_is_member)


async def gate_ok(bot, user_id, category=None) -> bool:
    """Same live membership/join-request policy as the filtered prompt."""
    return not await missing_force_sub(bot, user_id, category)


async def send_force_sub(bot, chat_id, category=None, *,
                         user_id=None, missing=None, query=None):
    """Filtered requirements; pending delivery remains in the DB, not callback_data."""
    await force_sub.prompt(bot, chat_id, user_id if user_id is not None else chat_id,
        "sub2:g", category, member_check=_is_member, missing=missing, query=query)


async def resume_pending_delivery(bot, chat_id, user_id, file_id):
    """Mint a FRESH single-use token, then run the full delivery path — every
    validation layer still applies, and the token TTL restarts from now."""
    ttl = int((await db.get_settings()).get("token_ttl_minutes") or 10)
    token = await db.create_token(user_id, file_id, ttl, kind="deliver")
    await process_delivery(bot, chat_id, user_id, file_id, token)


async def resend_held_files(bot, chat_id, user_id):
    """Re-deliver every not-yet-deleted file the user already holds, ALL AT
    ONCE via one copyMessages batch (server-side copy from the own chat)."""
    mids = await db.pending_delivery_message_ids(user_id)
    if not mids:
        await bot.send_message(
            chat_id,
            "✅ Membership confirmed.\nYou have no files waiting — tap "
            "Download in the main bot to get one.")
        return
    await bot.send_message(chat_id,
                           "✅ Membership confirmed — sending your files…")
    try:
        sent = await bot.copy_messages(
            chat_id=chat_id, from_chat_id=chat_id, message_ids=mids[:100])
        delivered = [getattr(m, "message_id", None) for m in sent]
    except Exception as exc:
        log.error("copy_messages resend failed: %s", exc)
        await bot.send_message(
            chat_id,
            "⚠️ Failed to re-send your files. Please tap Download again.")
        return
    minutes = await _autodelete_minutes(user_id)
    if minutes and minutes > 0:
        await db.add_deletion(chat_id, [m for m in delivered if m],
                              db.now() + minutes * 60, bot="bot2")
        note = (f"⏳ These files will be auto-deleted in "
                f"{human_duration(minutes * 60)}.")
    else:
        note = "📌 These files will stay in the chat."
    await bot.send_message(chat_id, note)


async def on_checksub2(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """'I've Joined' under Bot 2's own force-sub prompt. Resumes the pending
    delivery (stored in the DB, v4.7.1) with a fresh token, else re-sends the
    user's held files."""
    query = update.callback_query
    user = query.from_user
    pend = await db.get_pending_delivery(user.id)
    category = None
    if pend and pend.get("file_id"):
        _item = await db.get_item_by_file_id(pend["file_id"])
        category = ((_item or {}).get("category")
                    or await db.resolve_category(pend["file_id"]))
    missing = await missing_force_sub(context.bot, user.id, category)
    if not missing:
        await query.answer("Thanks for joining!")
        try:
            await query.edit_message_text("✅ Membership confirmed.")
        except Exception:
            pass
        if pend and pend.get("file_id"):
            await db.clear_pending_delivery(user.id)
            await resume_pending_delivery(context.bot, user.id, user.id,
                                          pend["file_id"])
        else:
            await resend_held_files(context.bot, user.id, user.id)
    else:
        await query.answer(
            "A few channels are still needed — list refreshed.", show_alert=True)
        await send_force_sub(context.bot, user.id, category,
                             user_id=user.id, missing=missing, query=query)


async def on_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Record pending join requests so they also satisfy Bot 2's gate."""
    req = update.chat_join_request
    await db.record_join_request(req.from_user.id, req.chat.id)
    log.info("bot2 recorded join request from %s", req.from_user.id)


# ══════════════════════════════════════════════════════════════
#  v4.7: BROADCAST (same UX as Bot 1; audience = Bot 2 starters)
# ══════════════════════════════════════════════════════════════
_BROADCAST_PENDING = {}


@admin_only
async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reply mode: FORWARD the replied-to message to every Bot 2 user (keeps
    the 'Forwarded from' tag and media as-is). Inline (/broadcast <text>):
    copy the command message itself. The bot first asks for an auto-delete
    timer, THEN sends — paced (~3/sec) with 429 retry_after handling — and
    queues every copy for deletion with Bot 2's own sweeper (bot='bot2')."""
    msg = update.message
    target = msg.reply_to_message
    if target is None and not msg.text.partition(" ")[2].strip():
        await update.message.reply_text(
            "Usage: reply to any message with /broadcast to forward it to "
            "all Bot 2 users — or /broadcast <text>.\n"
            "The bot then asks after how long the broadcast should be "
            "deleted from users.")
        return
    if target is not None:
        _BROADCAST_PENDING[update.effective_user.id] = {
            "mode": "forward", "chat_id": msg.chat_id,
            "message_id": target.message_id}
    else:
        _BROADCAST_PENDING[update.effective_user.id] = {
            "mode": "copy", "chat_id": msg.chat_id,
            "message_id": msg.message_id}
    await update.message.reply_text(
        "⏳ After how many hours or minutes should this broadcast message be "
        "deleted from users?\n\n"
        "Reply with e.g. <code>2h</code>, <code>30m</code>, <code>1h 2m</code> "
        "— or <code>never</code> to keep it forever.\n"
        "Send /cancel to abort.",
        parse_mode="HTML")


async def _run_broadcast(bot, job):
    """Paced (~0.35 s apart, under Telegram's global limit) + 429 retry_after
    honoured per user (up to 3 attempts) — every user eventually receives it."""
    ids = await db.all_user_ids_for("bot2")
    total = len(ids)
    pace = 0.35
    sent = failed = 0
    delivered = {}
    for i, uid in enumerate(ids):
        ok = False
        for attempt in range(3):
            try:
                if job["mode"] == "forward":
                    m = await bot.forward_message(
                        chat_id=uid, from_chat_id=job["chat_id"],
                        message_id=job["message_id"])
                else:
                    m = await bot.copy_message(
                        chat_id=uid, from_chat_id=job["chat_id"],
                        message_id=job["message_id"])
                ok = True
                mid = getattr(m, "message_id", None)
                if mid:
                    delivered.setdefault(uid, []).append(mid)
                break
            except Exception as exc:
                wait = getattr(exc, "retry_after", None)
                if wait is not None:                 # Telegram 429 — honor it
                    log.info("bot2 broadcast 429: retry user %s after %ss",
                             uid, wait)
                    await asyncio.sleep(min(float(wait) + 1.0, 30.0))
                    continue
                log.debug("bot2 broadcast to %s failed permanently: %s",
                          uid, exc)
                break
        if ok:
            sent += 1
        else:
            failed += 1
        await asyncio.sleep(pace)
        if total > 100 and i and i % 100 == 0:
            log.info("bot2 broadcast progress: %d/%d (sent=%d failed=%d)",
                     i, total, sent, failed)
    return sent, failed, delivered


async def broadcast_pending_reply(update: Update,
                                  context: ContextTypes.DEFAULT_TYPE):
    """Free-text handler (group 1) capturing the admin's auto-delete answer.
    Ignores everyone else (no pending broadcast for them)."""
    user = update.effective_user
    if not user:
        return
    job = _BROADCAST_PENDING.get(user.id)
    if not job:
        return
    from utils import is_admin
    if not await is_admin(user.id):
        return
    text = (update.message.text or "").strip()
    if text.lower() in ("/cancel", "cancel"):
        _BROADCAST_PENDING.pop(user.id, None)
        await update.message.reply_text(
            "✖️ Broadcast cancelled — nothing was sent.")
        return
    seconds = parse_duration(text)
    if seconds is None:
        await update.message.reply_text(
            "⚠️ Could not understand that time. Try <code>2h</code>, "
            "<code>30m</code>, <code>1h 2m</code> — or <code>never</code>.",
            parse_mode="HTML")
        return
    _BROADCAST_PENDING.pop(user.id, None)
    _ids_n = len(await db.all_user_ids_for("bot2"))
    await update.message.reply_text(
        f"📣 Broadcasting to {_ids_n} Bot 2 users… "
        f"(~{_ids_n * 0.35 / 60:.0f} min — paced to respect Telegram limits "
        "so EVERY user receives it. You can keep using the bot meanwhile; "
        "I'll report when done.)")
    sent, failed, delivered = await _run_broadcast(context.bot, job)
    if seconds > 0 and delivered:
        delete_at = db.now() + seconds
        for uid, mids in delivered.items():
            await db.add_deletion(uid, mids, delete_at, bot="bot2")
        tail = (f"🗑 Auto-delete scheduled — the broadcast disappears from "
                f"every user in {human_duration(seconds)}.")
    elif seconds > 0:
        tail = "⚠️ Nothing was delivered, so no auto-delete was scheduled."
    else:
        tail = "📌 Kept forever — this broadcast will NOT be auto-deleted."
    await update.message.reply_text(
        f"✅ Done. Sent: {sent} · Failed: {failed}\n{tail}")


@admin_only
async def cmd_checkram(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/checkram — RAM of the single process that hosts BOTH bots (that total
    is what Render bills against), plus a per-bot estimate."""
    await update.message.reply_text(format_ram_report(), parse_mode="HTML")

WELCOME = (
    "👋 This bot delivers your files.\n\n"
    "Use the *Get File* button from the main bot to receive a file here.\n\n"
    "Configure how long files stay in this chat with:\n"
    "/setautodelete 5min · 2hour · 12hour · 7day · never\n"
    "/withfilemessages [time] <text> — set your own deletion notice"
)


# ── auto-delete queue ─────────────────────────────────────────
async def sweep_deletions(context: ContextTypes.DEFAULT_TYPE):
    """Delete any delivered messages whose timer has elapsed.
    v4.0: scoped to Bot 2's own messages — broadcasts are sent by Bot 1 and
    can only be deleted by Bot 1 (its own sweeper handles those)."""
    due = await db.due_deletions(bot="bot2")
    for entry in due:
        for message_id in entry.get("message_ids", []):
            try:
                await context.bot.delete_message(entry["chat_id"], message_id)
            except Exception:
                pass
        await db.remove_deletion(entry["_id"])


def schedule_sweeper(application: Application):
    jq = application.job_queue
    if jq is None:
        return
    for job in jq.get_jobs_by_name("sweep"):
        job.schedule_removal()
    jq.run_repeating(sweep_deletions, interval=60, first=15, name="sweep")


async def _autodelete_minutes(user_id, category=None):
    """Auto-delete is an admin-controlled PER-CATEGORY setting — per-user
    overrides are intentionally ignored so regular users cannot keep files
    longer. Falls back to the global default when no category is resolved."""
    minutes = None
    if category:
        cat = await db.get_category(category)
        if cat:
            minutes = cat.get("auto_delete_minutes")
    if minutes is None:
        settings = await db.get_settings()
        minutes = settings.get("auto_delete_minutes")
    return int(minutes or 0)


async def _protect_flag(category):
    """Per-category /protect (block forwarding/saving); global fallback."""
    if category:
        cat = await db.get_category(category)
        if cat:
            return bool(cat.get("protect_content"))
    return bool((await db.get_settings()).get("protect_content"))


async def _db_channel_for(item):
    """Resolve the Database Channel that physically holds this item's files."""
    cat_key = item.get("category")
    if cat_key:
        cat = await db.get_category(cat_key)
        if cat and cat.get("db_channel_id"):
            return cat["db_channel_id"]
    # Legacy items (or a deleted category) fall back to the global setting.
    return (await db.get_settings()).get("db_channel_id")


# ── custom with-file notice (/withfilemessages) ───────────────
# {N Duration} (and a few aliases) is replaced with the real time left before
# the delivered file is auto-deleted.
_DURATION_TOKEN_RE = re.compile(
    r"\{\s*n?[ _-]?duration\s*\}|\{\s*time\s*\}|\{\s*delete[ _-]?time\s*\}",
    re.IGNORECASE)


def render_withfile_message(template, minutes):
    """Substitute the {N Duration} placeholder with the real deletion time."""
    try:
        m = int(minutes or 0)
    except (TypeError, ValueError):
        m = 0
    dur = human_duration(m * 60) if m > 0 else "never (kept forever)"
    return _DURATION_TOKEN_RE.sub(dur, template or "")


async def _apply_autodelete_all(minutes):
    """Set the auto-delete timer globally AND on every pipeline, so the
    'all delivered files' promise of /setautodelete is actually true even
    when a pipeline carries its own (older) timer."""
    minutes = int(minutes)
    await db.update_settings({"auto_delete_minutes": minutes})
    for c in await db.list_categories():
        await db.update_category(c["key"], {"auto_delete_minutes": minutes})


async def _withfile_template(category=None):
    """Custom post-delivery notice; a per-pipeline value wins over the global."""
    if category:
        cat = await db.get_category(category)
        if cat and cat.get("with_file_message"):
            return cat["with_file_message"]
    return (await db.get_settings()).get("with_file_message")


async def withfilemessages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: set the custom text posted after a file is delivered.

    Usage: /withfilemessages [time] <text>
      * an optional leading time (7day · 1hour · 30min · never) also sets the
        global auto-delete timer (all pipelines);
      * {N Duration} anywhere in <text> is replaced with the real time left
        before the file is deleted.
    """
    from utils import is_admin
    if not await is_admin(update.effective_user.id):
        await update.message.reply_text(
            "⛔ This command can be used only by admins.")
        return
    args = list(context.args or [])
    if not args:
        cur = await _withfile_template()
        minutes = await _autodelete_minutes(None)
        sample = (render_withfile_message(cur, minutes) if cur
                  else f"⏳ This file will be auto-deleted in {human_duration(minutes * 60)}.")
        await update.message.reply_text(
            "Usage: /withfilemessages [time] <text>\n"
            "• optional leading time (7day · 1hour · 30min) also sets the "
            "global auto-delete timer\n"
            "• {N Duration} in your text is replaced with the real delete time\n\n"
            "Examples:\n"
            "  /withfilemessages 7day ⏳ This file is removed in {N Duration}.\n"
            "  /withfilemessages Grab it before {N Duration} — then it is gone!\n\n"
            f"Current message:\n{sample}")
        return
    seconds = parse_duration(args[0])
    if seconds is not None:
        args = args[1:]
        await _apply_autodelete_all(seconds // 60)
    text = " ".join(args).strip()
    if not text:
        await update.message.reply_text(
            "Please include the message text.\n"
            "Usage: /withfilemessages [time] <text>")
        return
    await db.update_settings({"with_file_message": text})
    minutes = seconds // 60 if seconds is not None else await _autodelete_minutes(None)
    preview = render_withfile_message(text, minutes)
    prefix = (f"Auto-delete timer set to {human_duration(seconds)} for all files.\n"
              if seconds is not None else "")
    await update.message.reply_text(
        f"✅ {prefix}Your with-file message is saved.\n\nPreview:\n{preview}")


# ══════════════════════════════════════════════════════════════
#  v5.0: STORAGE CHAT + WATERMARKS
# ══════════════════════════════════════════════════════════════
# Telegram file_ids are BOT specific and the database stores a video only as
# {db_message_id, caption}. Bot 2 therefore needs its own handle on every
# video: the FIRST time one is used it is copied ONCE into the /storage chat
# (server-side, no download), that message is kept, and its file_id plus
# Telegram's thumbnail file_id are remembered. Repeat deliveries, and every
# watermarked cover, then cost nothing extra.
async def _storage_chat():
    """The configured storage chat (None when /storage was never run)."""
    raw = await db.get_storage_chat()
    if raw in (None, "", 0):
        return None
    if isinstance(raw, str) and raw.startswith("@"):
        return raw           # a public @username was stored as given
    try:
        return int(raw)
    except (TypeError, ValueError):
        return raw if raw else None


def _parse_chat_id(text):
    """A numeric id, or @username / t.me link, or None."""
    raw = str(text or "").strip()
    if raw.startswith("https://t.me/"):
        return "@" + raw[len("https://t.me/"):].strip("/")
    if raw.startswith("@"):
        return raw
    return int(raw) if raw.lstrip("-").isdigit() else None


def _forwarded_chat_id(message):
    """The chat a message was forwarded from (Bot API 7 origin, legacy field)."""
    origin = getattr(message, "forward_origin", None)
    chat = getattr(origin, "chat", None)
    if chat is not None and getattr(chat, "id", None):
        return chat.id
    legacy = getattr(message, "forward_from_chat", None)
    return getattr(legacy, "id", None)


async def _download_file(bot, file_id):
    """Bytes of a Telegram file, or None (never raises)."""
    try:
        handle = await bot.get_file(file_id)
        return bytes(await handle.download_as_bytearray())
    except Exception as exc:
        log.warning("v5.0: download failed for %s: %s",
                    str(file_id)[:28], type(exc).__name__)
        return None


@admin_only
async def cmd_storage(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/storage <chat_id | @username | off> — the chat Bot 2 caches videos and
    rendered covers in. A forwarded message from that chat works too: Bot 2
    reads the chat it came from. Posting rights are verified before saving."""
    message = update.message
    args = list(context.args or [])
    raw = " ".join(args).strip()
    if raw.lower() in ("off", "none", "clear", "reset"):
        await db.set_storage_chat(None)
        await update.message.reply_text(
            "🗑 <b>Storage chat cleared.</b>\n\n"
            "Deliveries fall back to plain server-side copies (no albums, "
            "no watermarks). Set it again with /storage &lt;chat_id&gt;.",
            parse_mode="HTML")
        return
    target = None
    if raw:
        target = _parse_chat_id(raw)
        if target is None:
            await update.message.reply_text(
                "Usage: /storage &lt;chat_id | @username | off&gt;\n\n"
                "Easiest way: forward me any message from the chat (or "
                "channel) that should hold the cache — I read the chat it "
                "came from.\n\n"
                "Bot 2 must be able to POST there, so add it as an admin "
                "with post rights.", parse_mode="HTML")
            return
    else:
        target = _forwarded_chat_id(message)
        if not target and message.reply_to_message is not None:
            target = _forwarded_chat_id(message.reply_to_message)
        if not target:
            await update.message.reply_text(
                "Forward me a message from the chat Bot 2 should cache in — "
                "or send /storage &lt;chat_id&gt; (<code>off</code> to clear).",
                parse_mode="HTML")
            return
    title, chat = None, None
    try:
        chat = await context.bot.get_chat(target)
        title = getattr(chat, "title", None) or getattr(chat, "username", None)
    except Exception as exc:
        log.warning("v5.0: get_chat(%s) failed: %s", target, exc)
    try:
        probe = await context.bot.send_message(
            chat_id=target,
            text="✅ This chat is now Bot 2's storage cache.\n"
                 "Videos and watermarked covers are kept here so repeat "
                 "deliveries are instant. Please leave this message alone.")
    except Exception as exc:
        await update.message.reply_text(
            f"❌ I cannot post in that chat: <code>{type(exc).__name__}</code>\n\n"
            "Add Bot 2 as an admin with post rights there, then run /storage "
            "again.", parse_mode="HTML")
        return
    await db.set_storage_chat(getattr(chat, "id", None) or target)
    try:
        await context.bot.delete_message(target, probe.message_id)
    except Exception:
        pass
    await update.message.reply_text(
        f"✅ <b>Storage chat linked</b>\n{('Title: ' + str(title) + chr(10)) if title else ''}"
        f"Chat id: <code>{target}</code>\n\n"
        "Bot 2 now copies each video here ONCE to get its own file_id and "
        "Telegram thumbnail — repeat deliveries, albums and watermark covers "
        "come from that cache.\n"
        "Change it any time with /storage &lt;chat_id&gt;, clear it with "
        "/storage off.", parse_mode="HTML")


async def _ensure_video_copy(bot, item, video, storage=None):
    """Copy one video into the storage chat once; return the cached row.

    Row: {file_id (Bot 2's own), thumbnail_file_id, chat_id}. None when the
    copy failed or no storage chat is configured — callers then fall back to
    today's copy_message path.
    """
    message_id = (video or {}).get("db_message_id")
    if not message_id:
        return None
    category = item.get("category")
    cached = await db.video_cache_get(category, message_id)
    if cached and cached.get("file_id"):
        return cached
    storage = storage or await _storage_chat()
    if not storage:
        return None
    channel = await _db_channel_for(item)
    if not channel:
        return None
    try:
        copied = await bot.copy_message(
            chat_id=storage, from_chat_id=channel, message_id=message_id)
    except Exception as exc:
        log.warning("v5.0: storage copy of video %s failed: %s",
                    message_id, type(exc).__name__)
        return None
    media = getattr(copied, "video", None)
    file_id = getattr(media, "file_id", None)
    if not file_id:
        log.warning("v5.0: storage copy of %s returned no video", message_id)
        return None
    thumb = getattr(media, "thumbnail", None)
    return await db.video_cache_put(
        category, message_id, storage, file_id, getattr(thumb, "file_id", None))


async def _watermarked_cover(bot, item, video, mark, info=None):
    """Rendered cover photo file_id for (video, watermark) — built once.

    The base is the video's OWN Telegram thumbnail (never the video), the
    rendered photo is uploaded once to the storage chat and its file_id is
    cached per (category, video message id, watermark id).
    """
    message_id = (video or {}).get("db_message_id")
    if not message_id:
        return None
    category = item.get("category")
    mark_id = (mark or {}).get("id")
    cached = await db.cover_cache_get("bot2", category, message_id, mark_id)
    if cached:
        return cached
    info = info or await _ensure_video_copy(bot, item, video)
    thumb_id = (info or {}).get("thumbnail_file_id")
    if not thumb_id:
        log.info("v5.0: video %s has no Telegram thumbnail - delivered "
                 "unwatermarked", message_id)
        return None
    thumbnail = await _download_file(bot, thumb_id)
    mark_image = await _download_file(bot, mark.get("file_id"))
    if not thumbnail or not mark_image:
        return None
    try:
        rendered = watermarks.render(
            thumbnail, mark_image, mark.get("position_x"),
            mark.get("position_y"), mark.get("size_pct"), mark.get("opacity"))
    except Exception as exc:
        log.warning("v5.0: compositing video %s failed: %s", message_id, exc)
        return None
    storage = (info or {}).get("chat_id") or await _storage_chat()
    uploaded = await _send_with_retry(bot.send_photo, chat_id=storage,
                                      photo=BytesIO(rendered))
    if uploaded is None:
        log.warning("v5.0: cover upload for video %s failed", message_id)
        return None
    photos = getattr(uploaded, "photo", None) or []
    if not photos:
        return None
    return await db.cover_cache_put(
        "bot2", category, message_id, mark_id, photos[-1].file_id)


async def _wm_preview_source(bot, chat_id):
    """Base image for the wizard preview: the Telegram thumbnail of the
    newest indexed video (copied into the storage chat once)."""
    if not await _storage_chat():
        raise watermarks.WatermarkSourceError(
            "Set my storage chat first with /storage — the video thumbnail "
            "comes from there.")
    item = await db.latest_item_with_videos()
    if not item:
        raise watermarks.WatermarkSourceError(
            "No indexed video with a thumbnail yet — scan a post first, then "
            "run this again.")
    videos = [v for v in (item.get("videos") or []) if v.get("db_message_id")]
    for video in videos[:5]:
        info = await _ensure_video_copy(bot, item, video)
        thumb_id = (info or {}).get("thumbnail_file_id")
        if not thumb_id:
            continue
        data = await _download_file(bot, thumb_id)
        if data:
            return data
    raise watermarks.WatermarkSourceError(
        "The newest post's videos have no Telegram thumbnail, so there is "
        "nothing to preview a mark on. Try a post that has a thumbnail.")


async def _wm_mark_bytes(bot, file_id):
    data = await _download_file(bot, file_id)
    if not data:
        raise watermarks.WatermarkSourceError(
            "I could not download that image. Send it again.")
    return data


async def _wm_ready(bot):
    if await _storage_chat():
        return True, ""
    return False, ("⚠️ Set my storage chat first with /storage — watermarked "
                   "covers are built from the videos cached there.")


bot2_wizard = watermarks.WatermarkWizard(
    label="Bot 2 watermark",
    preview_hint="the newest post's video thumbnail",
    command="setwatermark",
    save_mark=lambda data: db.add_watermark(db.BOT2_WATERMARKS, data),
    list_marks=lambda: db.list_watermarks(db.BOT2_WATERMARKS),
    get_mark=lambda mark_id: db.get_watermark(db.BOT2_WATERMARKS, mark_id),
    delete_mark=lambda mark_id: db.delete_watermark(db.BOT2_WATERMARKS,
                                                    mark_id),
    preview_source=_wm_preview_source,
    mark_bytes=_wm_mark_bytes,
    ready=_wm_ready,
)


async def cmd_setwatermark(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setwatermark — owner-only wizard: image or STATIC sticker, position,
    size, opacity, preview on a video thumbnail, save. Each run adds one."""
    await bot2_wizard.start(update, context)


async def cmd_listwatermark(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/listwatermark — every saved watermark with preview and delete."""
    await bot2_wizard.send_list(update, context)


# ── delivery ──────────────────────────────────────────────────
# Delivery hotfix: use Bot API copy_message; no source-message prefetch.
_COPY_ATTEMPTS = 4
_COPY_GAP = 0.4


async def _copy_delivery_message(bot, **kwargs):
    """Retry actual flood waits, honoring the full wait (including >30s)."""
    from datetime import timedelta
    from telegram.error import RetryAfter
    for attempt in range(_COPY_ATTEMPTS):
        try:
            return await bot.copy_message(**kwargs)
        except RetryAfter as exc:
            delay = exc.retry_after
            seconds = delay.total_seconds() if isinstance(delay, timedelta) else float(delay)
            log.warning("copy_message RetryAfter mid=%s wait=%.1fs attempt=%s/%s",
                        kwargs['message_id'], seconds, attempt + 1, _COPY_ATTEMPTS)
            if attempt + 1 == _COPY_ATTEMPTS:
                return None
            await asyncio.sleep(max(0.0, seconds) + 1.0)
        except Exception as exc:
            # Do not call a programming/permission/missing-source error a 429.
            log.error("copy_message failed mid=%s error=%s",
                      kwargs['message_id'], type(exc).__name__)
            return None
    return None


def _has_files(item):
    """v4.9.31: ANY deliverable media — a cover + PDF post has no videos."""
    return bool(item and (item.get('videos') or item.get('srts')
                          or item.get('docs')))


def _video_caption_kwargs(media, settings, *, keep_source=True):
    """The caption rules of the existing delivery (v4.0/v4.7), unchanged.

    `keep_source=True` (albums, sendVideo) always carries the video's own
    caption — sendMediaGroup/sendVideo do not inherit it the way copyMessage
    does. `keep_source=False` reproduces the old copy_message behaviour: a
    caption is passed ONLY when /addfilecaption added something."""
    from html import escape, unescape
    import re as _re
    original = (media.get('caption') or '').strip()
    html_extra = settings.get('file_caption_extra_html')
    plain_extra = settings.get('file_caption_extra')
    if html_extra:
        # Stored source captions are plain text; do not parse them as HTML.
        caption = (escape(original) + '\n' + str(html_extra).strip()).strip()
        # Never truncate midway through an HTML tag/entity. Oversized
        # formatted captions use the plain fallback instead.
        if len(caption) <= 1024:
            return {'caption': caption, 'parse_mode': 'HTML'}
        extra = plain_extra or unescape(_re.sub('<[^>]*>', '', str(html_extra)))
        caption = (original + '\n' + str(extra).strip()).strip()[:1024]
        return {'caption': caption} if caption else {}
    if plain_extra:
        caption = (original + '\n' + str(plain_extra).strip()).strip()[:1024]
        return {'caption': caption} if caption else {}
    if keep_source and original:
        return {'caption': original[:1024]}
    return {}


async def _send_with_retry(call, **kwargs):
    """Any Bot API send with the same flood-wait policy as copy_message:
    honour the full RetryAfter; any other error returns None (never raises)."""
    from datetime import timedelta
    from telegram.error import RetryAfter
    for attempt in range(_COPY_ATTEMPTS):
        try:
            return await call(**kwargs)
        except RetryAfter as exc:
            delay = exc.retry_after
            seconds = (delay.total_seconds() if isinstance(delay, timedelta)
                       else float(delay))
            log.warning("v5.0: %s RetryAfter %.1fs attempt=%s/%s",
                        getattr(call, '__name__', 'send'), seconds,
                        attempt + 1, _COPY_ATTEMPTS)
            if attempt + 1 == _COPY_ATTEMPTS:
                return None
            await asyncio.sleep(max(0.0, seconds) + 1.0)
        except Exception as exc:
            log.error("v5.0: %s failed: %s",
                      getattr(call, '__name__', 'send'), type(exc).__name__)
            return None
    return None


async def _queue_deletions(chat_id, message_ids, minutes):
    ids = [m for m in (message_ids or []) if m]
    if ids and minutes and minutes > 0:
        await db.add_deletion(chat_id, ids, db.now() + minutes * 60,
                              bot='bot2')


async def _copy_videos(bot, chat_id, videos, *, channel, settings, protect,
                       minutes):
    """Today's behaviour: one server-side copy_message per video."""
    count = failed = 0
    for pos, video in enumerate(videos):
        kwargs = dict(chat_id=chat_id, from_chat_id=channel,
                      message_id=video['db_message_id'],
                      protect_content=protect)
        kwargs.update(_video_caption_kwargs(video, settings, keep_source=False))
        sent = await _copy_delivery_message(bot, **kwargs)
        if sent is None:
            failed += 1
        else:
            count += 1
            await _queue_deletions(chat_id, [getattr(sent, 'message_id', None)],
                                   minutes)
        if pos + 1 < len(videos):
            await asyncio.sleep(_COPY_GAP)
    return count, failed


async def _send_single_video(bot, chat_id, row, *, channel, settings, protect,
                             minutes):
    """One video by its cached file_id — sendVideo(video, cover) — keeping that
    video's own caption (and the /addfilecaption extra) exactly like the
    copy_message path does. Falls back to a plain copy when Telegram refuses."""
    kwargs = dict(chat_id=chat_id, video=row['file_id'],
                  protect_content=protect)
    if row.get('cover_file_id'):
        kwargs['cover'] = row['cover_file_id']
    kwargs.update(_video_caption_kwargs(row['video'], settings))
    sent = await _send_with_retry(bot.send_video, **kwargs)
    if sent is None:
        log.warning("v5.0: sendVideo failed for %s - copying it instead",
                    row['video'].get('db_message_id'))
        return await _copy_videos(bot, chat_id, [row['video']], channel=channel,
                                  settings=settings, protect=protect,
                                  minutes=minutes)
    await _queue_deletions(chat_id, [getattr(sent, 'message_id', None)], minutes)
    return 1, 0


async def _send_album(bot, chat_id, rows, *, channel, settings, protect,
                      minutes):
    """sendMediaGroup of up to 10 videos, order kept, covers included.

    InputMediaVideo DOES accept `cover` (Bot API 7.6+), so a watermarked video
    rides the album like any other — no separate sendVideo is needed. Each item
    is an InputMediaVideo with its OWN caption (`InputMediaVideo.caption`), so
    every video keeps the caption it has today under copy_message."""
    media = []
    for row in rows:
        media.append(InputMediaVideo(
            media=row['file_id'], cover=row.get('cover_file_id') or None,
            **_video_caption_kwargs(row['video'], settings)))
    messages = await _send_with_retry(
        bot.send_media_group, chat_id=chat_id, media=media,
        protect_content=protect)
    if not messages:
        log.warning("v5.0: album of %d failed - falling back per video",
                    len(rows))
        return await _send_videos_individually(
            bot, chat_id, rows, channel=channel, settings=settings,
            protect=protect, minutes=minutes)
    ids = [getattr(m, 'message_id', None) for m in (messages or [])]
    ids = [i for i in ids if i]
    await _queue_deletions(chat_id, ids, minutes)
    return len(ids), max(0, len(rows) - len(ids))


async def _send_videos_individually(bot, chat_id, rows, *, channel, settings,
                                    protect, minutes):
    count = failed = 0
    for position, row in enumerate(rows):
        c, f = await _send_single_video(
            bot, chat_id, row, channel=channel, settings=settings,
            protect=protect, minutes=minutes)
        count += c
        failed += f
        if position + 1 < len(rows):
            await asyncio.sleep(_COPY_GAP)
    return count, failed


async def _deliver_videos(bot, chat_id, item, videos, *, channel, settings,
                          protect, minutes):
    """v5.0 video delivery. Returns (delivered, failed).

    Route (verified against the Bot API docs, see GUIDE.md):
      * /storage not set      -> today's behaviour: one copy_message per video
      * otherwise             -> Bot 2's own cached file_ids sent as albums of
                                 up to 10 (order kept), a lone video through
                                 sendVideo(video, cover)
      * a video without a Telegram thumbnail -> delivered unwatermarked, logged
      * album or sendVideo failure -> per-video sendVideo, then copy_message
      * every video keeps its OWN caption, in an album or alone
    """
    if not videos:
        return 0, 0
    storage = await _storage_chat()
    if not storage:
        return await _copy_videos(bot, chat_id, videos, channel=channel,
                                  settings=settings, protect=protect,
                                  minutes=minutes)
    marks = await db.list_watermarks(db.BOT2_WATERMARKS)
    mark = watermarks.pick(marks) if marks else None
    prepared = []
    for video in videos:
        info = await _ensure_video_copy(bot, item, video, storage)
        row = {'video': video, 'file_id': (info or {}).get('file_id'),
               'cover_file_id': None}
        if row['file_id'] and mark:
            row['cover_file_id'] = await _watermarked_cover(
                bot, item, video, mark, info)
        prepared.append(row)
    # Contiguous runs keep the post's order; at most 10 videos per album.
    groups, run = [], []
    for row in prepared:
        if row['file_id']:
            run.append(row)
            if len(run) == 10:
                groups.append(('album', run))
                run = []
        else:
            if run:
                groups.append(('album', run))
                run = []
            groups.append(('copy', [row['video']]))
    if run:
        groups.append(('album', run))
    count = failed = 0
    for kind, rows in groups:
        if kind == 'copy':
            c, f = await _copy_videos(bot, chat_id, rows, channel=channel,
                                      settings=settings, protect=protect,
                                      minutes=minutes)
        elif len(rows) == 1:
            c, f = await _send_single_video(
                bot, chat_id, rows[0], channel=channel, settings=settings,
                protect=protect, minutes=minutes)
        else:
            c, f = await _send_album(
                bot, chat_id, rows, channel=channel, settings=settings,
                protect=protect, minutes=minutes)
        count += c
        failed += f
        await asyncio.sleep(_COPY_GAP)
    return count, failed


async def _deliver_files(bot, chat_id, item, *, index=None, note=True):
    """Deliver selected video(s), subtitles and documents without downloading.

    v5.0: videos go through _deliver_videos (albums + watermarked covers when
    Bot 2 has its /storage chat, today's per-file copies otherwise).
    Documents (PDF/zip/epub/...) and subtitles stay individual server-side
    copies, after the videos, with the same protect_content flag, the same
    per-copy gap and one auto-delete entry each. An item with no video but a
    PDF still delivers that PDF.

    Return the number delivered; a zero-delivery attempt need not burn a token.
    """
    channel = await _db_channel_for(item)
    if not channel:
        await bot.send_message(chat_id, "❌ Delivery channel is not configured.")
        return 0
    category = item.get('category')
    settings = await db.get_settings()
    minutes = await _autodelete_minutes(chat_id, category)
    protect = await _protect_flag(category)
    videos = item.get('videos') or []
    docs = item.get('docs') or []
    if index is None:
        selected = list(videos)
    elif 0 <= index < len(videos):
        selected = [videos[index]]
    else:
        # Legacy button or a no-video item: never crash, never skip the files.
        selected = []
    entries = []
    if index is None or index == 0 or not videos:
        entries += list(item.get('srts') or [])
    # Documents belong to the ITEM, not to one version: always delivered last.
    entries += list(docs)
    count, failed = await _deliver_videos(
        bot, chat_id, item, selected, channel=channel, settings=settings,
        protect=protect, minutes=minutes)
    for pos, media in enumerate(entries):
        kwargs = dict(chat_id=chat_id, from_chat_id=channel,
                      message_id=media['db_message_id'],
                      protect_content=protect)
        sent = await _copy_delivery_message(bot, **kwargs)
        if sent is None:
            failed += 1
        else:
            count += 1
            await _queue_deletions(chat_id, [getattr(sent, 'message_id', None)],
                                   minutes)
        if pos + 1 < len(entries):
            await asyncio.sleep(_COPY_GAP)
    if failed:
        message = ("⚠️ Some files could not be delivered. Please request them again from the main bot."
                   if count else
                   "⚠️ No files were delivered. Please try the same Get File link again, or request a new one from the main bot.")
        await bot.send_message(chat_id, message)
    if count and note:
        template = await _withfile_template(category)
        default = (f"⏳ These files will be auto-deleted in {human_duration(minutes * 60)}."
                   if minutes and minutes > 0 else "📌 These files will stay in the chat.")
        await bot.send_message(chat_id, render_withfile_message(template, minutes)
                               if template else default)
    return count


async def send_item(bot, chat_id, item, index, note=True):
    """Compatibility for existing chooser buttons selecting one version."""
    return await _deliver_files(bot, chat_id, item, index=index, note=note)


# Serialize a token's simultaneous taps in this one-process deployment.
# Entries are reference-counted and removed once holders/waiters finish.
_delivery_token_locks = {}


async def process_delivery(bot, chat_id, user_id, file_id, token):
    entry = _delivery_token_locks.setdefault(token, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            return await _process_delivery_once(bot, chat_id, user_id, file_id, token)
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            _delivery_token_locks.pop(token, None)


async def _process_delivery_once(bot, chat_id, user_id, file_id, token):
    _rec = await db.get_user(user_id)
    if _rec and _rec.get("banned"):
        await bot.send_message(
            chat_id, await _ban_msg())
        return
    doc = await db.get_token(token)
    if (not doc or doc.get("kind") != "deliver" or doc.get("used")
            or doc.get("expires_at", 0) < db.now()):
        await bot.send_message(
            chat_id,
            "⌛ This download link is invalid or has expired.\n"
            "Go back to the main bot and tap Download again.",
        )
        return
    if doc.get("user_id") != user_id or doc.get("file_id") != file_id:
        await bot.send_message(chat_id, "🚫 This link was not issued for you.")
        return

    item = await db.get_item_by_file_id(file_id)
    # v4.9.31: a document-only item (cover + PDF) has no videos; it must still
    # deliver. Before this, EVERY PDF post died here with "no longer available".
    if not _has_files(item):
        await bot.send_message(chat_id, "❌ This file is no longer available.")
        return

    # Consume the token only after at least one file was actually copied.

    # v4.9.9: premium users skip the shortener, so Gate 2 (bot1) never logs
    # them. Log their fetch HERE instead — same row format as regular users
    # (elapsed 0s, real category, real count, 👑 premium in Via) — so
    # /verified_users and /verified_users <id> show them exactly like regular
    # users. Regular users are already logged at Gate 2, so this only fires
    # for premium (no double-counting).
    try:
        if await db.premium_active(user_id):
            _fu = None  # This helper has no Update; use the stored user below.
            _ud = await db.get_user(user_id) or {}
            await db.record_verification(
                user_id,
                name=(getattr(_fu, "full_name", None)
                      or getattr(_fu, "first_name", None)
                      or _ud.get("name") or _ud.get("first_name")),
                username=(getattr(_fu, "username", None)
                          or _ud.get("username")),
                elapsed=0.0,
                category=item.get("category"),
                link_type="👑 premium")
    except Exception as exc:
        log.warning("premium fetch log failed: %s", exc)

    # v4.8.3: per-file copy_message delivery (the pre-v4.7 proven path).
    # The copyMessages batch failed on production with 400 "Chat not found";
    # per-file copies keep working AND let /addfilecaption ride UNDER each
    # file's own caption. One auto-delete entry per file (tagged bot2);
    # the notice is posted once by the last send_item call.
    db_channel = await _db_channel_for(item)
    if not db_channel:
        log.error("delivery failed: no db_channel for %s (category=%s)",
                  file_id, item.get("category"))
        await bot.send_message(chat_id,
                               "❌ Delivery channel is not configured.")
        return
    log.info("delivering %s: %d videos + %d srts + %d docs -> user %s",
             file_id, len(item.get("videos") or []),
             len(item.get("srts") or []), len(item.get("docs") or []),
             chat_id)
    delivered = await _deliver_files(bot, chat_id, item)
    if delivered:
        await db.mark_token_used(token)
    return delivered


# ── handlers ──────────────────────────────────────────────────
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await db.touch_user(user.id, bot="bot2")   # v4.7: Bot 2 audience
    record = await db.get_user(user.id)
    if record and record.get("banned"):
        await update.message.reply_text(await _ban_msg())
        return

    args = context.args or []
    if args and args[0].startswith("deliver_"):
        rest = args[0][len("deliver_"):]
        # v4.7.1: SINGLE-token link (Telegram caps /start payloads at
        # 64 chars). rpartition: file_id may contain '_'.
        file_id, _, token = rest.rpartition("_")
        item = await db.get_item_by_file_id(file_id)
        category = (item or {}).get("category") or \
            await db.resolve_category(file_id)
        missing = await missing_force_sub(context.bot, user.id, category)
        if missing:
            await db.set_pending_delivery(user.id, file_id)
            await send_force_sub(context.bot, user.id, category, missing=missing)
            return
        await process_delivery(context.bot, user.id, user.id, file_id, token)
        return

    # v4.7: a bare /start is gated too — after joining, held files
    # are re-sent ALL AT ONCE.
    missing = await missing_force_sub(context.bot, user.id)
    if missing:
        await send_force_sub(context.bot, user.id, missing=missing)
        return

    await update.message.reply_text(WELCOME)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Command list (v4.7, regrouped); admins see Bot 2's admin panel."""
    from utils import is_admin
    text = (
        "📖 <b>Commands</b>\n\n"
        "/start — Start the bot (re-sends your held files)\n"
        "/help — Show this list\n\n"
        "Files arrive when you tap 📥 Get File in the main bot — every "
        "video, subtitle and document (📄 PDF and other files) of the post "
        "are delivered together, in one go.")
    if update.effective_user and await is_admin(update.effective_user.id):
        text += (
            "\n\n🛠 <b>Admin commands</b>\n"
            "\n<b>▸ Messaging</b>\n"
            "/broadcast &lt;message&gt; — send to every Bot 2 user (or reply to a message; asks for an auto-delete timer first)\n"
            "\n<b>▸ Delivery</b>\n"
            "/setautodelete &lt;time&gt; — auto-delete timer for delivered files\n"
            "/withfilemessages [time] &lt;text&gt; — the deletion notice text\n"
            "\n<b>▸ Watermarks</b> (owner only)\n"
            "/storage &lt;chat_id | off&gt; — the chat videos &amp; covers are cached in\n"
            "/setwatermark — new watermark: image/sticker · position · size · opacity · preview\n"
            "/listwatermark — every watermark: preview · delete\n"
            "\n<b>▸ Force-subscribe</b> (same shared list as Bot 1)\n"
            "/setforcesub &lt;channel_id | off&gt; [category] — require a channel to join\n"
            "/forcesublist — every required channel (global + per category)\n"
            "/forcesubremove &lt;channel_id | category | global&gt; — remove one\n"
            "\n<b>▸ System</b>\n"
            "/checkram — RAM usage: both bots together + per-bot estimate")
    await update.message.reply_text(text, parse_mode="HTML")


async def setautodelete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: sets the GLOBAL auto-delete timer for every delivered file."""
    from utils import is_admin
    if not await is_admin(update.effective_user.id):
        await update.message.reply_text(
            "⛔ This command can be used only by admins.")
        return
    args = context.args or []
    if not args:
        await update.message.reply_text(
            "Usage: /setautodelete <time>\nExamples: 5min · 15min · 2hour · 7day · never"
        )
        return
    seconds = parse_duration(args[0])
    if seconds is None:
        await update.message.reply_text("Could not parse that duration. Try 5min / 2hour / never.")
        return
    # Reaches EVERY pipeline so "all delivered files" is actually true,
    # even when a pipeline carried its own older timer (the 1-hour bug).
    await _apply_autodelete_all(seconds // 60)
    await update.message.reply_text(
        f"✅ All delivered files will now be auto-deleted after {human_duration(seconds)}."
    )


async def on_download(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    _rec = await db.get_user(query.from_user.id)
    if _rec and _rec.get("banned"):
        await query.answer(await _ban_msg(),
                           show_alert=True)
        return
    _, file_id, index, owner = (query.data or "").split(":")
    if query.from_user.id != int(owner):
        await query.answer("This button was not issued for you.", show_alert=True)
        return
    await query.answer()
    item = await db.get_item_by_file_id(file_id)
    if not _has_files(item):
        await query.edit_message_text("❌ This file is no longer available.")
        return
    try:
        many = ((item.get("videos") or []) + (item.get("srts") or [])
                + (item.get("docs") or []))
        await query.edit_message_text(
            "📤 Sending your files…" if len(many) > 1 else "📤 Sending your file…")
    except Exception:
        pass
    await send_item(context.bot, query.from_user.id, item, int(index))


# ── application factory ───────────────────────────────────────
def build_bot2() -> Application:
    app = Application.builder().token(config.BOT2_TOKEN).updater(None).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("setautodelete", setautodelete))
    app.add_handler(CommandHandler("withfilemessages", withfilemessages))
    # v4.7: /broadcast (Bot 2 audience) + /checkram
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CommandHandler("checkram", cmd_checkram))
    # v4.7: /broadcast (Bot 2 audience) + /checkram
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CommandHandler("checkram", cmd_checkram))
    # v5.0: storage chat + the owner-only watermark wizard (Bot 2)
    app.add_handler(CommandHandler("storage", cmd_storage))
    app.add_handler(CommandHandler("setwatermark", cmd_setwatermark))
    app.add_handler(CommandHandler("listwatermark", cmd_listwatermark))
    app.add_handler(CallbackQueryHandler(bot2_wizard.on_callback,
                                         pattern=r"^wm:"))
    # v4.9.31: force-sub ADMIN SURFACE on Bot 2. The same three coroutines
    # Bot 1 uses — one shared settings/category document, so either bot
    # configures one list. Imported lazily (bot1_admin is a big module that
    # imports bot1 lazily itself) and never forked.
    from bot1_admin import (cmd_forcesublist, cmd_forcesubremove,
                            cmd_setforcesub)
    app.add_handler(CommandHandler("setforcesub", cmd_setforcesub))
    app.add_handler(CommandHandler("forcesublist", cmd_forcesublist))
    app.add_handler(CommandHandler("forcesubremove", cmd_forcesubremove))
    app.add_handler(CallbackQueryHandler(on_download, pattern=r"^dl:"))
    # v4.7: Bot 2's own force-sub gate — join requests + 'I've Joined' button
    app.add_handler(CallbackQueryHandler(on_checksub2, pattern=r"^sub2:"))
    app.add_handler(ChatJoinRequestHandler(on_join_request))
    # v5.0: the watermark wizard's free-text / media answers. Group 1 runs
    # only for the admin who has a wizard open (own UpdateFilter, PTB 21), and
    # these are registered BEFORE the broadcast handler: PTB runs only the
    # FIRST matching handler per group, and the broadcast filter is a bare
    # TEXT one.
    class _WizardTextFilter(filters.UpdateFilter):
        name = "bot2_watermark_text"

        def filter(self, update):
            user = getattr(update, "effective_user", None)
            return bool(user and bot2_wizard.active(user.id))

    class _WizardMediaFilter(filters.UpdateFilter):
        name = "bot2_watermark_media"

        def filter(self, update):
            user = getattr(update, "effective_user", None)
            return bool(user and bot2_wizard.active(user.id))

    app.add_handler(MessageHandler(filters.TEXT & _WizardTextFilter(),
                                   bot2_wizard.on_text), group=1)
    app.add_handler(MessageHandler(
        (filters.PHOTO | filters.Document.ALL | filters.Sticker.ALL)
        & _WizardMediaFilter(), bot2_wizard.on_media), group=1)
    # v4.7: captures the admin's auto-delete answer after /broadcast
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,
                                   broadcast_pending_reply), group=1)
    return app
