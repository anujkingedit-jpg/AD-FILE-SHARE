# AD-FILE-SHARE · DOCUMENT DELIVERY + BOT 2 FORCE-SUB + SHORTENER WIZARD (v4.9.31)

Root service only (Bots 1 + 2). `FUN/` (Funbot) is untouched. No worker,
LinkGuard or environment changes.

## Fix ZIP contents (copy to the REPOSITORY ROOT — never into FUN/)
    bot1.py                          modified  coverless items + 📄 badge on the button
    bot1_admin.py                    modified  /addshortener wizard + shared command imports
    bot2.py                          modified  document delivery, force-sub commands, help
    db.py                            modified  docs[] in group_items, plural force-sub allowlist
    main.py                          modified  Bot 2 command menu
    root_index.py                    modified  docs in commit, reclassify_docs for rescans
    scanner.py                       modified  documents classified as "doc"
    shortener.py                     modified  classified live probe()
    BOT4-INTEGRATION-PROMPT.md       NEW       prompt for a third-party bot (Bot 4)
    test_v4931_docs_delivery.py      NEW       15 tests
    test_v4931_force_sub_bot2.py     NEW       10 tests
    test_v4931_shortener_wizard.py   NEW       22 tests
    GUIDE.md                         this file
    CHANGELOG.multi-update.md        updated   v4.9.31 entry

Commit them together, then redeploy ONLY the Bots 1 + 2 Render service.
No new environment variables, no dependency changes, no DB migration.

## 1. Documents (PDF, zip, epub, docx, txt, …) are first-class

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

## 2. Force-sub commands on Bot 2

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

## 3. Guided shortener add — `/addshortener`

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

## 4. Bot 4 integration prompt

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
