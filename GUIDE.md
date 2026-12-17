# AD-FILE-SHARE · WATERMARKS + ALBUM DELIVERY (v5.0)

Root service only (Bots 1 + 2). `FUN/` (Funbot) and Bot 4 (`worker.js`,
LinkGuard) are untouched. No environment changes, no deploy by the author.

## Fix ZIP contents (copy to the REPOSITORY ROOT — never into FUN/)

    bot1.py                        modified  hidden cover-watermark wizard + watermarked covers
    bot2.py                        modified  /storage, /setwatermark, /listwatermark, albums, covers
    db.py                          modified  watermark + cache collections, storage-chat setting
    main.py                        modified  Bot 2 admin menu (storage/watermark commands)
    watermarks.py                  NEW       shared renderer + wizard engine for both bots
    requirements.txt               modified  + Pillow
    test_watermarks.py             NEW       53 tests
    GUIDE.md                       this file

Commit them together, then redeploy ONLY the Bots 1 + 2 Render service.
`pip install -r requirements.txt` once (Pillow is the only new package).
No new environment variables and no database migration: every new collection is
created on first use and all old documents read exactly as before.

## 0. Start here (5 minutes)

1. **Bot 2 → `/storage <chat_id>`** (or forward any message from that chat).
   Use a private channel/group where **Bot 2 is an admin with post rights** — the
   command proves posting works before it saves anything. This chat is Bot 2's
   cache: without it nothing below changes and deliveries behave exactly like
   v4.9.31.
2. **Bot 2 → `/setwatermark`** — the wizard: image/static sticker → position →
   size → opacity → preview (on the newest post's video thumbnail) → 💾 Save.
   Each run adds one mark; with two or more saved, every delivery picks one at
   random. `/listwatermark` previews and deletes.
3. **Bot 1 → `/setcustomwatermarks`** — the same wizard, but it previews on your
   **last posted cover**. The command is hidden on purpose: it is not in the
   command menu, not in `/help`, and anyone who is not an admin gets no answer at
   all. `/listcustomwatermarks` lists, previews and deletes.

## 1. Bot 2 watermarks — `/storage`, `/setwatermark`, `/listwatermark`

Telegram file_ids are **bot specific** and the database stores a video only as
`{db_message_id, caption}`. So Bot 2 needs its own handle on each video:

* The **first** time a video is used, Bot 2 copies it **once** into the storage
  chat (server-side — no download, no upload) and keeps that message. It records
  its own `file_id`, Telegram's `thumbnail.file_id` and the chat id in
  `bot2_video_cache`, keyed by `(category, video message id)`.
* Repeat deliveries of the same post then need no copy at all — which is the
  point of the storage chat: a post with 20+ videos delivers instantly the second
  time.
* Only the **thumbnail** is ever downloaded. The video bytes never touch the
  process.

The wizard (`/setwatermark`, owner/admin only, listed in `/help` and in the
command menu):

| Step | What happens |
|---|---|
| 1 | send a photo, an image file (JPEG/PNG/WEBP) or a **static** sticker. Animated and video stickers are rejected with a clear reason and the step stays open. |
| 2 | position: `Top-Left` `Top-Right` `Bottom-Left` `Bottom-Right` `Center` `Custom X/Y` (custom asks X, then Y — 0-100 %) |
| 3 | size: 1-100 % of the image width, height proportional (quick buttons 10/20/30/50 or type a number) |
| 4 | opacity: 25/50/75/100 % or 1-100 typed |
| 5 | preview on the **newest indexed post's video thumbnail**, with `💾 Save` · `🔄 Start Over` · `✖️ Cancel` |
| 6 | saved into `bot2_watermarks`: `{file_id, kind, position_x, position_y, size_pct, opacity, added_at}` — one document per run |

Position is a percentage of the **free space** (image size minus mark size): 0 %
is the edge, 100 % the opposite edge, 50 % exact centre — so a mark can never be
cut off by the border.

`/listwatermark` shows every mark with its position, size and opacity plus
`👁 Preview #n` and `🗑 Delete #n` (delete asks for confirmation).

### Delivery with watermarks

* **0 watermarks** → no watermarking at all.
* **1** → applied to every video; **2+** → one is picked **per delivery**
  (all videos of that delivery share it, so a post looks consistent).
* Per video: the composited cover (thumbnail + mark, via Pillow) is uploaded to
  the storage chat **once** and cached in `bot2_cover_cache` keyed by
  `(category, video message id, watermark id)`.
* The video is then sent with `sendVideo(video=<Bot 2's file_id>,
  cover=<cover photo file_id>)` — never `thumbnail`, never `copy_message`.
* A video with **no Telegram thumbnail** is delivered unwatermarked and logged.
* Any `sendVideo` failure falls back to `copy_message` and is logged.
* Caption rules, `protect_content`, the auto-delete queue, the delivery order and
  the force-sub gate are unchanged.

## 2. Bot 1 watermarks — `/setcustomwatermarks`, `/listcustomwatermarks`

Same wizard and same renderer, previewed on the **last posted cover** (the newest
posted item's cover). If Bot 1 cannot download that cover it copies it **once**
into the owner's chat to obtain a file_id of its own (`bot1_cover_sources`), then
continues.

* Saved in `bot1_watermarks` with the same fields.
* `_post_cover()`: **0** names = the cover is posted exactly as before, **1** =
  it is applied, **2+** = one is picked at random **per post**.
* The composited image is uploaded with the post itself; the returned photo
  `file_id` is cached per `(cover_message_id, watermark id)` in
  `bot1_cover_cache`, so re-posting the same cover re-uploads nothing.
* `has_spoiler`, the bold caption + `caption_entities` and the styled
  (green/blue/red) buttons are kept exactly as they are today.
* **Any** failure — download, compositing, upload — falls back to the
  unwatermarked cover and is logged: a post is never lost over a watermark.
* Nothing else depends on the old cover `file_id`: `scanner` and
  `root_index.commit()` only carry `cover_file_id` as data, and the only reader is
  `_post_cover` itself (verified: `grep cover_file_id` → `bot1.py` only).

The two commands are deliberately **hidden**: not in `COMMANDS` (so never in
`set_my_commands`, the menu or `/help`) and registered separately in
`build_bot1()`, like `/addsticker`. A non-admin gets **no reply at all**.

## 3. Album delivery (Bot 2)

A post with 2+ videos is now sent with **`sendMediaGroup`** instead of one
`copy_message` per video:

* 2-10 videos per album, chunks of 10 in the post's original order, every
  returned `message_id` queued for auto-delete in one entry.
* `protect_content`, the force-sub gate, token consumption and the failure
  messages are unchanged.
* Documents (PDF/zip/…) and subtitles are still sent as individual copies, after
  the albums.
* **Captions are unchanged:** every video keeps its **own** caption, in an album
  and in a lone `sendVideo` alike — `InputMediaVideo.caption` is set from
  `_video_caption_kwargs(video, settings)`, the same helper (and the same
  `/addfilecaption` extra, HTML when possible) the `copy_message` path uses. A
  video with no caption and no extra carries none.
* **`cover` in albums — verified:** `InputMediaVideo` has a `cover` field (Bot API
  7.6+, and `python-telegram-bot` 21.11 exposes it on `InputMediaVideo` and
  `sendVideo`), and `sendMediaGroup` takes `InputMediaVideo` objects. So the
  watermarked route needs **no** separate `sendVideo`: a watermarked video rides
  the album with its own cover. A single video in a post is sent with
  `sendVideo(video, cover)` (albums require 2-10 items).
* Album failure (any error, including a rejected payload) falls back to
  per-video `sendVideo` and is logged; a `sendVideo` failure falls back to
  `copy_message`.
* **Without a storage chat configured,** videos keep today's path exactly: one
  server-side `copy_message` per video, in order. `/storage` is the opt-in for
  both albums and watermarks.

## Tests (all run offline, Telegram mocked, MongoDB mocked)

    python3 -m venv .venv && . .venv/bin/activate
    pip install -r requirements.txt mongomock-motor pytest pytest-asyncio

    python test_all.py                                                  # 432/440
    python -m pytest -q -o asyncio_mode=auto test_watermarks.py         # 53 passed
    python -m pytest -q -o asyncio_mode=auto test_root_index.py test_force_sub.py \
      test_return_proof.py test_resilience_admin.py test_delivery_hotfix.py \
      test_linkguard.py test_v4931_docs_delivery.py test_v4931_force_sub_bot2.py \
      test_v4931_shortener_wizard.py test_bandwidth.py                  # 279 passed
    python -m pytest -q -o asyncio_mode=auto test_v4911_bold_captions.py # 10 passed, 2 failed (pre-existing)
    python test_v4910_profile_links.py                                  # 10/10
    python test_live.py                                                 # ASGI ROUTE TEST: PASS

`test_all.py` reports 432/440 both **before and after** this change; its 8
failures are pre-existing stale assertions (shortener mocks that predate
`outbound.py`, the v4.9.10 time parser, per-file copy order, entity-based
captions). `test_v4911_bold_captions.py` still has its 2 pre-existing
`verified_users` failures and must be run on its own.

What `test_watermarks.py` covers: rendering (all presets, size % of width, opacity
blending, clamping, a tall mark, a non-image), the wizard (static sticker, animated
and video sticker rejection, non-image document, preset and custom X/Y, typed and
out-of-range values, preview on a real thumbnail, save payload, Start Over,
Cancel, one mark per run, that a stranger gets no answer), the list (labels,
preview, delete with confirmation), Bot 2 delivery (unchanged path without
storage, album order/per-video captions/auto-delete, storage copy and cover cache re-use, one
mark per delivery with 2+, missing thumbnail, album and `sendVideo` fallbacks,
documents/subtitles staying individual, chunks of 10, `protect_content`, `/storage`
persist + verify + forwarded + `off`) and Bot 1 covers (as-is, watermarked +
cached re-upload, failure fallback, random pick with 2+, styled buttons kept,
hidden commands).

## Rollback

Redeploy the previous commit.

* Nothing is migrated or deleted. Without `/storage` set, Bot 2 takes exactly the
  old `copy_message` path; with it unset again (`/storage off`) it reverts at once.
* `watermarks.py` absent from an older deploy simply means the new commands do not
  exist; the saved marks stay in `bot1_watermarks` / `bot2_watermarks` untouched,
  and the cached file_ids in `bot2_video_cache` / `*_cover_cache` are ignored.
* Bot 1 posts are unaffected: with no marks, `_post_cover()` is unchanged.

## Not tested here

A real Telegram post/delivery and the Render deployment. Verify in production:
`/storage`, then `/setwatermark` (save two marks → two deliveries show a random
one), then a 3-video post (one album, each video with its own caption, all three
auto-deleted), then
`/setcustomwatermarks` and `/dripnow <category>` (the posted cover is
watermarked, the spoiler and the green button are intact).

## Earlier release (v4.9.31) — already live, kept for reference

### 1. Documents (PDF, zip, epub, docx, txt, …) are first-class

Before: every document that was not an image or a video was classified as a
**subtitle**. A cover + PDF post therefore had no videos, and Bot 2 refused the
whole item with “This file is no longer available.” — the PDF was never copied.

Now:

* `scanner.classify_from_botapi()` / `classify_message()` return **`doc`** for any
  document that is not image/video; `.srt` (by file name) and unnamed
  `text/plain` stay `srt`; video-as-document (e.g. `.mkv` with `video/…`) is still
  `video`.
* `db.group_items()` adds a **`docs[]`** list to each item, in message order, and
  attaches it to the current item exactly like `srts` (a document before any cover
  is dropped, as before).
* `root_index.commit()` writes `docs[]`; `stage()`/`stage_message()` keep the
  document's `file_name` for the button label.
* `bot2._deliver_files()` copies every document **after** the videos and subtitles,
  with the same `protect_content`, the same per-copy gap and one auto-delete queue
  entry each. Documents belong to the item, so they are delivered even when the
  tap selects one video version.
* An item with **zero videos** and one PDF now posts a cover, keeps its
  **Download** button and delivers the PDF (the old `if not item["videos"]`
  guards are replaced by `_has_files()`, which accepts videos, srts or docs).
* Coverless items fall back to their first video, then document, then subtitle, so
  a post is never skipped for lack of a photo.
* The Download button shows a document hint: `📄 notes.pdf` (single named file),
  `📄 PDF` (several PDFs) or `📄 Files` (mixed) — no ids, no raw names for
  nameless files.
* `/rescandb` repairs old posts: `root_index.reclassify_docs()` rewrites a stored
  `srt` row to `doc` when the re-scan classifies that message as a document. The
  normal guarded upsert cannot do this (a scan stages an older rank than the live
  row), so the repair is explicit and only ever moves `srt → doc`.

Proof (fake bot, real pipeline `stage_message → drain → commit → process_delivery`):

| Scenario | Before | After |
|---|---|---|
| cover + PDF only | kind `srt`, item `videos=[]`, delivery refused, **0 copies** | kind `doc`, item `docs=[2]`, **1 copy (id 2)**, `protect_content=True`, 1 deletion row |
| cover + video + srt + PDF | PDF stored as `srt` (delivered mislabeled) | PDF in `docs=[4]`, copies in order `2 (video), 3 (srt), 4 (doc)` |

### 2. Force-sub commands on Bot 2

`/setforcesub`, `/forcesublist` and `/forcesubremove` are now registered on
**both** bots and reuse the same coroutines from `bot1_admin` (no fork, same
output). They read and write the same `settings` / `categories` documents, so a
channel added from Bot 2 gates Bot 1 and vice versa.

* Private-chat + admin check as today; a non-admin gets the existing refusal and
  no data.
* Bot 2's `/help` admin section lists the three commands, and they are in Bot 2's
  command menu.
* Small fix required for per-category overrides: the plural
  `force_sub_channel_ids` was missing from `db.CATEGORY_EDITABLE`, so
  `/setforcesub <id> <category>` reported success and saved nothing (Bot 1
  included). It is now stored. Command output is unchanged.

### 3. Guided shortener add — `/addshortener`

Almost every provider in this market speaks one family format:

```
GET https://<domain>/api?api=<key>&url=<url>&format=text
```

New wizard on Bot 1:

1. `/addshortener` (or `/shortenerapi add` with no arguments) asks for the
   **domain** — `vplink.in` and `https://arolinks.com/api` are both accepted.
2. It asks for the **API key**; the key message is deleted when Telegram allows it.
3. It shows “⏳ Testing your provider…” and makes a **real call** with a disposable
   URL.
4. On success it saves and replies with the site name, the normalized base
   (`https://<host>/api`), the masked key and “live test passed”.

Normalisation and validation:

* bare host → `https://<host>/api`; a host with a path keeps it (and the live test
  decides); `/api` and `/` are normalised;
* rejects non-http(s) schemes, spaces, IPs, ports, logins (`@`), and anything
  without a plausible domain/TLD — with a clear message and a re-ask;
* site name is derived from the host (`vplink.in` → `vplink`, `www.` stripped);
  a name clash asks for another name instead of overwriting;
* `/cancel` (or the ✖️ button) at any step; a failed test or an invalid domain
  saves nothing and offers **🔁 Try again** or cancel.

Generic family support: there is no provider allowlist. `shortener.probe()`
classifies the response — success (JSON `shortenedUrl`/`short_url`, or plain text),
the provider's own error sentence (`status: error`, shown to the admin), HTML /
empty / nonsense (“this domain does not look like a shortener API”), timeout,
unreachable, and HTTP errors (incl. a 405 that explains the POST-only mismatch).
The key is never logged, echoed or returned; only `abcd...wxyz` is shown.

The one-line syntax is unchanged: `/shortenerapi add <site> <api_base> <api_key>`.

### 4. Bot 4 integration prompt

`BOT4-INTEGRATION-PROMPT.md` is a self-contained prompt to paste into
genspark.ai for the owner of another bot. It describes Bot 4 accurately (POST
`/api/shorten` with `X-API-Key`, GET `/api/shorten/compat` family shape with
`api`/`url`/`format=json|text`, both response/error tables, the Developer API
screen, the add-shortener flow with its live test, provider storage with
rotation / pause / resume, per-attempt logs) and the failure policy: try another
provider, then deliver directly — never hand out an unprotected link. It ends with
an acceptance-test list and the twelve common mistakes (405 due to the wrong
route, JSON to the compat route, unencoded `url`, treating an error payload as
success, …). No secrets and no reference to this repo's internals.

## Tests (all run offline, Telegram mocked, MongoDB mocked)

    python3 -m venv .venv && . .venv/bin/activate
    pip install -r requirements.txt mongomock-motor pytest pytest-asyncio

    python test_all.py                                             # 432/440
    python -m pytest -q --asyncio-mode=auto test_root_index.py test_force_sub.py test_return_proof.py   # 120 passed
    python -m pytest -q --asyncio-mode=auto test_bandwidth.py test_delivery_hotfix.py test_linkguard.py # 83 passed
    python -m unittest test_resilience_admin                        # 20 OK
    python test_v4910_profile_links.py                              # 10/10
    python -m pytest -q --asyncio-mode=auto test_v4911_bold_captions.py  # 11 passed (run alone)
    python test_live.py                                             # ASGI ROUTE TEST: PASS
    node --experimental-sqlite test_worker_return_proof.mjs         # 24/24

New tests (run together with the suites above):

    python -m pytest -q --asyncio-mode=auto \
      test_v4931_docs_delivery.py test_v4931_force_sub_bot2.py test_v4931_shortener_wizard.py
    # 15 + 10 + 22 passed

`test_all.py` reports 432/440 both before and after; its 8 failures are
pre-existing stale assertions (shortener mocks that predate `outbound.py`, the
v4.9.10 time parser, per-file copy order, entity-based captions). `test_v4911` must
be run on its own — combining it with other modules in one pytest process leaks
fixture state (reproduced on a clean clone).

## Rollback

Redeploy the previous commit. No data migration ran, nothing was deleted.

* Old `files` documents keep their `srts[]`; new code reads missing `docs[]` as
  empty, so old posts deliver exactly as before.
* New items gain `docs[]`; the previous code ignores the field, so a rollback
  simply stops delivering documents again (no crash, no data loss).
* Shorteners added by the wizard are normal rows in the `shorteners` collection;
  the old `/shortenerapi` dashboard lists and removes them.
* Bot 2's extra command handlers and the recovered per-category force-sub list are
  additive; removing the code leaves the stored channels in place.

## Not tested here

A real Telegram post/delivery and the Render deployment. Verify in production:
post one cover + PDF item with `/dripnow <category>`, tap Download, confirm the
PDF arrives and auto-deletes; then `/rescandb <category>` on an old PDF post and
confirm it now delivers. Force-sub: add a channel from Bot 2 and confirm Bot 1 and
Bot 2 both gate it. Shortener: `BOT4-INTEGRATION-PROMPT.md` section 7 covers the
third-party acceptance list.
