# AD-FILE-SHARE — v4.9.31 (documents · Bot 2 force-sub · shortener wizard)

Backward-compatible against `main` @ c0ab834. Bots 1 + 2 only; `FUN/` untouched.
No worker, LinkGuard or environment changes.

## 1. Documents are first-class (PDF, zip, epub, docx, txt, …)

- New raw kind `doc` in `scanner.classify_message` / `classify_from_botapi`
  (extension/mime based; `.srt` and unnamed `text/plain` stay `srt`;
  video-as-document stays `video`).
- `db.group_items()` adds `docs[]` per item (after videos/srts, attached like srts).
- `root_index.commit()` writes `docs[]`; `stage()` keeps `file_name`.
- `root_index.reclassify_docs()` repairs rows earlier versions stored as `srt`
  during `/rescandb`.
- `bot2._deliver_files()` copies docs after videos and srts — same
  `protect_content`, same per-copy gap, one auto-delete entry each; docs belong
  to the item, so a version tap still delivers them.
- `bot2._has_files()` replaces every `if not item["videos"]` guard: a cover + PDF
  item posts, keeps its Download button and delivers.
- `bot1.do_post` / `_post_cover` fall back cover → video → doc → srt, and the
  Download button carries a `📄 <file>` / `📄 PDF` / `📄 Files` badge.
- `bot2 /help` describes documents.

Proven before/after with the real pipeline + fake bot: cover + PDF only = refused
(“no longer available”, 0 copies) before, 1 copy + protect + auto-delete after.

## 2. Force-sub admin surface on Bot 2

- `/setforcesub`, `/forcesublist`, `/forcesubremove` registered on Bot 2 using
  the SAME `bot1_admin` coroutines (no fork, identical output) and the same
  settings/category documents.
- Bot 2 `/help` admin section + command menu list them.
- `db.CATEGORY_EDITABLE` now includes `force_sub_channel_ids` — per-category
  overrides were silently discarded before (both bots). Output unchanged.

## 3. Guided shortener add — `/addshortener`

- Domain → API key → live test → save. `/cancel` at any step; invalid domain or a
  failed test saves nothing and offers retry/cancel.
- Bare host → `https://<host>/api`; a path is kept; IPs/ports/logins/spaces and
  non-http(s) schemes rejected with clear messages.
- No provider allowlist: `shortener.probe()` classifies success, provider error
  message, HTML/empty (`not a shortener API`), timeout, unreachable and HTTP
  errors (405 explained); the key is never logged or echoed (mask only).
- Name clash asks for another name; old one-line `/shortenerapi add` unchanged;
  `/shortenerapi add` with no arguments starts the wizard.

## 4. Bot 4 integration prompt

- `BOT4-INTEGRATION-PROMPT.md` — self-contained, accurate to Bot 4 (`POST
  /api/shorten` + `X-API-Key`, `GET /api/shorten/compat` family shape, response
  and error tables, Developer API screen, add-site live test, provider storage
  with rotation/pause/resume, fail-open direct delivery, logs), acceptance tests
  and common mistakes.

## Files touched
- `bot1.py`, `bot1_admin.py`, `bot2.py`, `db.py`, `main.py`, `root_index.py`,
  `scanner.py`, `shortener.py`
- NEW `BOT4-INTEGRATION-PROMPT.md`, `test_v4931_docs_delivery.py`,
  `test_v4931_force_sub_bot2.py`, `test_v4931_shortener_wizard.py`
- `GUIDE.md`

## Verification
- `python test_all.py` 432/440 before and after (8 pre-existing stale checks).
- pytest `test_root_index + test_force_sub + test_return_proof` 120 passed;
  `test_bandwidth + test_delivery_hotfix + test_linkguard` 83 passed;
  `test_v4911_bold_captions` 11 passed (alone); `test_resilience_admin` 20 OK;
  `test_v4910_profile_links` 10/10; `test_live` PASS;
  `node --experimental-sqlite test_worker_return_proof.mjs` 24/24 (worker untouched).
- New: `test_v4931_docs_delivery` 15, `test_v4931_force_sub_bot2` 10,
  `test_v4931_shortener_wizard` 22 — all passed.

---

# AD-FILE-SHARE — v4.9.10 multi-update (bots 1 + 2 only)

Three backward-compatible changes against the latest `main` of
`https://github.com/vairegi/AD-FILE-SHARE`. Bot 3 (the `FUN/` directory)
is independent of `main.py` and is untouched.

## 1. Admin list + revoke — `/addadmin` (list) / `/radmin <id>`

- `db.list_admins_full()` returns every admin (ENV + DB-promoted) with
  `source`, `name`, `username`, `added_at`.
- `db.remove_db_admin(user_id)` drops a DB-promoted row; False if not found.
- `cmd_addadmin`:
    * `/addadmin` (no args)  -> formatted monospace table with a
      `<code>/radmin <id></code>` action cell per DB row (tap → selects
      the command). ENV rows show `(env)`.
    * `/addadmin <user_id>` -> promote (LEGACY behaviour, unchanged).
- New `cmd_radmin` deletes a DB-promoted admin. ENV-listed admins are
  flagged, never revoked here (only env removal).

## 2. Multiple daily post times per category

- New `post_times` field on the category doc (canonical, list of HH:MM).
  Legacy `post_time` kept; every existing reader still works.
- `db.read_post_times(cat)` returns the slot list with back-compat fallback.
- `db.parse_post_times_csv(text)` parses comma-separated input.
- Wizard step 5/5 (`/addcategory`, `/editcategory`), `/setposttime`,
  `/categories` card, `/stats` all updated to show/accept multi-slot.
- `bot1.schedule_daily` registers one `run_daily` job PER slot
  (`daily_post:<key>:<HH:MM>`). Cleanup rule still matches `daily_post:*`.
  Atomic per-item `mark_posted` guarantees no item posts twice.

## 3. Bulk delivery (`send_media_group`)

- New `_deliver_bulk_media_groups` (`bot2.py`):
  * Videos chunked to ≤10 per `send_media_group` call.
  * Document files (.srt) sent in their own album of ≤10 (Telegram
    forbids mixed photo/video + document albums).
  * 429 RetryAfter/FloodWait honored (sleep `retry_after + 1`, up to
    5 retries per chunk), 1.0 s pacing between successful chunks.
  * `/addfilecaption` extra applied via paced `editMessageCaption`.
  * Single auto-delete queue entry per chunk (restart-safe, `bot=bot2`).
  * One trailing auto-delete / keep-forever notice.

## Files touched
- `db.py`
- `bot1.py`
- `bot1_admin.py`
- `bot2.py`

## Verification
- `python3 -m py_compile` clean on all four + utils/main.
- Imports succeed for utils, config, db, bot1, bot2, bot1_admin.
- Parser simulations passed: `_norm_hhmm`, `parse_post_times_csv`,
  `read_post_times` back-compat, migrate-to-categories seed.
- Legacy single-time categories: read_post_times returns the legacy
  `post_time` as a 1-slot list; `schedule_daily` schedules one job; the
  legacy `post_time` field is still written alongside `post_times`.
