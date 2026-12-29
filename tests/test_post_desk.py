import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from scout import post_desk
from scout.bot import callback_view, typography
from scout.bot_language import language_context
from scout.codex_gate import CodexGate
from scout.local import ScoutError
from scout.operations import Operations
from scout.recommendations import Recommendations
from scout.store import open_store
from test_operations import editorial_result, report_for


class Writer:
    def __init__(self, gate):
        self.gate = gate
        self.calls = 0

    async def research(self, schema, instructions, batch):
        async with self.gate.call(self):
            self.calls += 1
            result = {}
            for key, item in batch.items():
                if key.startswith("request_"):
                    result[key] = {"response": "Offline captions\n\nTry this locally."}
                    continue
                result[key] = {
                    "title": "زیرنویس محلی", "summary": "زیرنویس را آفلاین بسازید.",
                    "benefit": "صوت محلی است.", "caveats": "سرعت بررسی نشده است.",
                    "claims": [{"text": "ادعای آزمایشی", "reason": "دلیل آزمایشی"} for _ in item["claims"]],
                    "fa": "نمونهٔ متن آماده" if item["draft_allowed"] else "",
                    "telegram_fa": "زیرنویس\n\nروش ساخت\n\nنکته" if item["draft_allowed"] else "",
                    "telegram_en": "Captions\n\nLocal workflow\n\n💡 Try it" if item["draft_allowed"] else "",
                    "en": "Try local captions" if item["draft_allowed"] else "",
                }
            return result, None


class DeskTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.store = self.enterContext(open_store(root / "fixture.db"))
        self.db = self.store.db
        post_desk.initialize(self.db)
        self.store.control.set_language(123, "fa")
        self.store.editorial.set_enabled(True)
        self.store.investigation.set_enabled(True)
        Operations(self.db).configure(codex_calls=8)
        self.writer = Writer(CodexGate(self.db, root, probe=AsyncMock(return_value=True)))
        self.outbox = Recommendations(self.db)
        self.outbox.subscribe(123, True)

    def report(self, title, *, incomplete=False):
        candidate = editorial_result(self.store, title, 92)
        research = self.store.investigation
        job, _ = research.request_editorial(candidate, None)
        work = research.take("mock")
        report = report_for(work)
        if not incomplete:
            report["claims"] = report["claims"][:1]
            report["questions"] = []
            report["next_action"] = "review"
        research.complete(work, report, 4)
        item = self.outbox.claim(frozenset({123}))
        self.outbox.finish(item.id, "sent")
        return job

    def view(self, data, user=123):
        with language_context(self.store.control, user):
            return callback_view(self.store.control, data, user_id=user)

    async def test_persian_cards_copy_original_and_dedup(self):
        job = self.report("Captions")
        other = self.report("Subtitles")
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 2)
        self.assertIn("ready:X", self.actions("desk"))
        self.assertIn("ready:Telegram", self.actions("desk"))
        body, keys = self.view("posts:X:0:fa")
        self.assertIn("نمونهٔ متن آماده", body)
        entities = typography(body, keys)["entities"]
        quote = entities[1]
        start = quote.offset * 2
        text = body.encode("utf-16-le")[start:start + quote.length * 2].decode("utf-16-le")
        self.assertEqual(text, keys.inline_keyboard[0][0].copy_text.text)
        self.assertEqual(quote.type, "blockquote")
        self.assertEqual(keys.inline_keyboard[0][0].copy_text.text, "نمونهٔ متن آماده\n\nhttps://example.org/docs")
        self.assertIn("Try local captions", self.view(f"card:{job}:en")[0])
        self.assertIn("ادعای آزمایشی", self.view(f"investigation:report:{job}")[0])
        self.assertIn("دلیل آزمایشی", self.view(f"investigation:claim:{job}:1")[0])
        self.assertIn("Documented offline workflow", self.view(f"original:{job}")[0])
        self.assertNotIn("Try local captions", self.view("desk", 456)[0])
        with self.assertRaises(ScoutError):
            self.view(f"card:{job}:en", 456)
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 0)
        self.assertEqual(self.writer.calls, 1)
        self.assertEqual(self.outbox.counts(123), {"sent": 2})
        self.store.investigation.decision(other, 123, "reject")
        with self.assertRaises(ScoutError):
            self.view(f"card:{other}:en")

    async def test_incomplete_report_is_translation_only(self):
        job = self.report("Offline", incomplete=True)
        self.assertFalse(post_desk.ready_reports(self.db, 123))
        for _ in range(2):
            self.assertIn("صف", self.view(f"translate:{job}")[0])
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 1)
        self.assertIn("تأیید نشده", self.view(f"brief:{job}")[0])
        self.assertNotIn("نمونهٔ متن آماده", self.view("desk")[0])
        self.assertEqual(self.db.execute("SELECT count(*) FROM bot_post_copies").fetchone()[0], 1)

    async def test_stale_and_unvalidated_evidence_stays_out(self):
        job = self.report("Example")
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 1)
        with self.db:
            self.db.execute("""UPDATE investigation_reports SET report=json_set(report,
                '$.claims[0].evidence[0].current',json('false')) WHERE job_id=?""", (job,))
        self.assertFalse(post_desk.ready_reports(self.db, 123))
        self.assertNotIn("نمونهٔ متن آماده", self.view("desk")[0])
        with self.db:
            self.db.execute("UPDATE editorial_inputs SET provenance='authorized_feed'")
        self.assertFalse(post_desk.get_copy(self.db, job))
        self.assertFalse(post_desk.request_copy(self.db, job))

    async def test_allowance_and_cap(self):
        self.report("Captions")
        self.writer.gate.probe.return_value = False
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 0)
        self.assertEqual(self.writer.calls, 0)
        with self.db:
            self.db.execute("DELETE FROM codex_suspension")
            self.db.executemany("INSERT INTO codex_calls(started_at) VALUES (unixepoch())", [()] * 8)
        self.writer.gate.probe.return_value = True
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 0)
        self.assertEqual(self.writer.calls, 0)

    async def test_preserve_feed_credit(self):
        row = {"provenance": "authorized_feed", "attribution": None}
        self.assertIsNone(post_desk.attribution(row))
        row["attribution"] = json.dumps({"author": "Fixture", "canonical_url": "https://example.org/article",
                                         "license": "https://creativecommons.org/licenses/by/4.0/"})
        self.assertEqual(post_desk.attribution(row),
                         "Fixture · https://example.org/article\nCC BY 4.0 · https://creativecommons.org/licenses/by/4.0/")

    async def test_validation_rejects_urls_and_missing_translation(self):
        for value in ("متن https://example.org", "پست @fixture", "only English", "متن\u202e"):
            self.assertFalse(post_desk.valid_text(value, 200))
        self.assertFalse(post_desk.validated({}, {}))

    async def test_platforms_and_approved_channel(self):
        from unittest.mock import patch
        from scout import channel_posts
        from scout.bot_access import permitted
        job = self.report("[Both] Local captions")
        await post_desk.prepare(self.db, 123, self.writer)
        self.assertIn("Try local captions", self.view("posts:X:0:en")[0])
        text, keys = self.view("posts:Telegram:0:en")
        self.assertIn("Local workflow", text)
        self.assertEqual([e.type for e in typography(text, keys)["entities"]], ["bold", "blockquote", "text_link"])
        self.assertTrue(text.endswith("\n\n↳ @TheMissAI"))
        bot = AsyncMock()
        bot.send_message.return_value.message_id = 9
        with patch.dict("os.environ", SCOUT_PUBLIC_CHANNEL_ID="-100123456789"):
            shown, keys = self.view(f"previewtg:{job}:en")
            self.assertEqual(shown, text)
            self.assertEqual(typography(shown, keys)["entities"], channel_posts.formatting(text))
            action = keys.inline_keyboard[0][0].callback_data
            self.assertTrue(permitted("admin", action))
            self.assertFalse(permitted("editor", action))
            token = action.split(":")[-1]
            for owner, preview in [(456, text), (123, text + "!")]:
                with self.assertRaises(ScoutError):
                    await channel_posts.publish(bot, self.db, owner, job, "en", token, preview)
            self.assertEqual(await channel_posts.publish(bot, self.db, 123, job, "en", token, text),
                             "https://t.me/c/123456789/9")
            expected_sent = channel_posts.with_source_link(text, "https://example.org/docs", "en")
            from scout import publication_history
            record, = publication_history.entries(self.db,123)
            self.assertEqual((record["text"],record["report"],record["state"]), (expected_sent,job,"published"))
            self.assertIsNotNone(record["confirmed_at"])
            self.assertIn(f"receipt:Telegram:{record['id']}",self.actions("published:Telegram:0"))
            self.assertNotIn(f"posts:Telegram:{job}:fa",self.actions("ready:Telegram"))
            self.assertIn(f"posts:X:{job}:fa",self.actions("ready:X"))
            self.assertIn(expected_sent,self.view(f"receipt:Telegram:{record['id']}")[0])
            self.assertEqual(publication_history.entries(self.db,456),[])
            with self.assertRaises(ScoutError):
                await channel_posts.publish(bot, self.db, 123, job, "en", token, text)
            bot.send_message.assert_awaited_once()
            self.assertEqual(bot.send_message.await_args.args[1], expected_sent)
            self.assertEqual(bot.send_message.await_args.kwargs["entities"], channel_posts.formatting(expected_sent))
            self.assertNotIn("reply_markup", bot.send_message.await_args.kwargs)

    async def test_telegram_rich_formatting_and_signature(self):
        from scout import channel_posts
        job = self.report("[Both] Caption workflow")
        await post_desk.prepare(self.db, 123, self.writer)
        marked = ("🎬 ساخت زیرنویس\n\n🔹 **خروجی**: فایل زیرنویس _محلی_\n\n"
                  "دستور `caption --help` را ببینید.\n\n"
                  "```sh\ncaption --help\n\ncaption --version\n```\n\n"
                  "> ⚠️ سرعت بررسی نشده است.")
        with self.db:
            self.db.execute("UPDATE bot_post_copies SET result=json_set(result,'$.telegram_fa',?) WHERE job_id=?",
                            (marked, job))
        with patch.dict("os.environ", SCOUT_PUBLIC_CHANNEL_ID="-100123456789"):
            text, buttons = self.view(f"posts:Telegram:{job}:fa")
            preview, confirm = self.view(f"previewtg:{job}:fa")
            entities = typography(preview, confirm)["entities"]
            self.assertEqual(text, preview)
            self.assertEqual(typography(text, buttons)["entities"], entities)
            spans = [(e.type, text.encode("utf-16-le")[e.offset*2:(e.offset+e.length)*2].decode("utf-16-le"))
                     for e in entities]
            self.assertEqual(spans, [("bold", "🎬 ساخت زیرنویس"), ("bold", "خروجی"), ("italic", "محلی"),
                                    ("code", "caption --help"), ("pre", "caption --help\n\ncaption --version"),
                                    ("blockquote", "⚠️ سرعت بررسی نشده است."), ("text_link", "@TheMissAI")])
            self.assertEqual(next(e.language for e in entities if e.type == "pre"), "sh")
            self.assertNotIn("```", text)
            self.assertNotIn("**", text)
            self.assertEqual(text.count("@TheMissAI"), 1)
            self.assertTrue(text.endswith("\n\n↳ @TheMissAI"))
            self.assertNotIn("https://example.org/docs", text)
            self.assertNotIn("@TheMissAI", self.view(f"posts:X:{job}:en")[0])
            token = confirm.inline_keyboard[0][0].callback_data.split(":")[-1]
            # A formatting-only edit must invalidate an earlier approval.
            with self.db:
                self.db.execute("UPDATE bot_post_copies SET result=json_set(result,'$.telegram_fa',?) WHERE job_id=?",
                                (marked.replace("**خروجی**", "خروجی"), job))
            new_text, _ = self.view(f"previewtg:{job}:fa")
            self.assertEqual(new_text, text)
            bot = AsyncMock()
            with self.assertRaises(ScoutError):
                await channel_posts.publish(bot, self.db, 123, job, "fa", token, text)
            bot.send_message.assert_not_awaited()

    def test_telegram_formats_preserve_literal_code_and_credit(self):
        from scout import channel_posts
        row = {"provenance": "authorized_feed",
               "attribution": json.dumps({"author": "Fixture", "canonical_url": "https://example.org/article",
                    "license": "https://creativecommons.org/licenses/by/4.0/"}),
               "result": json.dumps({"telegram_en": "Tool\n\n```\nprint('**literal**')\n```\n\n@TheMissAI"})}
        text = channel_posts.draft(row, "https://example.org/docs", "telegram_en")
        self.assertIn("print('**literal**')", text)
        self.assertIn("Adapted from Fixture", text)
        self.assertEqual(text.count("@TheMissAI"), 1)
        self.assertTrue(text.endswith("\n\n↳ @TheMissAI"))
        self.assertEqual([e.type for e in text.entities], ["bold", "pre", "text_link"])

    async def test_links_overview_and_sources(self):
        self.assertEqual(post_desk.reader_link("https://raw.githubusercontent.com/Org/Repo/main/README.md"),
                         "https://github.com/Org/Repo")
        self.assertIn("تلگرام", self.view("overview")[0])
        for kind in ("web", "tg", "x"):
            self.assertIn("ذخیره", self.view(f"related:{kind}:1:0")[0])
        with self.db:
            self.db.execute("INSERT INTO telegram_sources(channel_id,title,checkpoint,username) VALUES (1,'Fixture',2,'example')")
            self.db.execute("""INSERT INTO telegram_posts VALUES
                (1,2,'2026-01-01','hidden text','https://t.me/example/2','["https://github.com/org/example"]',NULL)""")
        body, _ = self.view("related:tg:1:0")
        self.assertIn("t.me/example/2", body)
        self.assertNotIn("hidden text", body)

    async def test_revision_only_changes_requested_field(self):
        job = self.report("Rewrite")
        await post_desk.prepare(self.db, 123, self.writer)
        with self.db:
            self.db.execute("DELETE FROM bot_writing_days")
            self.db.execute("UPDATE bot_post_copies SET result=json_set(result,'$.en','Old','$.fa','قبلی')")
            self.db.execute("INSERT INTO bot_rewrites VALUES (?, 'en','Shorten',unixepoch())", (job,))
        self.assertEqual(post_desk.writing_batch(self.db, 123)[f"report_{job}"]["previous"], "Old")
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 1)
        result = post_desk.get_copy(self.db, job)
        self.assertEqual(result["fa"], "قبلی")
        self.assertEqual(result["en"], "Try local captions")
        self.assertFalse(self.db.execute("SELECT * FROM bot_rewrites").fetchall())

    async def test_persian_idea_without_research(self):
        job = editorial_result(self.store, "[Both] Caption idea", 90)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO editorial_rules VALUES (2,'Useful','Marketing')")
            self.db.execute("UPDATE editorial_jobs SET rule_version=2")
        evening = post_desk.utc_start(post_desk.time.time()) + 23 * 3600
        with patch("scout.post_desk.time", wraps=post_desk.time) as clock:
            clock.time.return_value = evening
            self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 1)
        self.assertIn("زیرنویس محلی", self.view("shortlist")[0])
        self.assertIn("زیرنویس محلی", self.view(f"candidate:{job}")[0])
        self.assertFalse(post_desk.ready_reports(self.db, 123))

    async def test_draft_beats_automatic_translation_retries_and_reserves_last_slot(self):
        untranslated = [self.report(f"[Both] Incomplete {n}", incomplete=True) for n in range(3)]
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO editorial_rules VALUES (2,'Useful','Marketing')")
            self.db.execute("UPDATE editorial_jobs SET rule_version=2")
            self.db.executemany("INSERT INTO bot_writing_retry VALUES (?,unixepoch())",
                                [(f"report_{job}",) for job in untranslated])
        morning = post_desk.utc_start(post_desk.time.time()) + 3600
        with patch("scout.post_desk.time", wraps=post_desk.time) as clock:
            clock.time.return_value = morning
            self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 0)
            self.assertEqual(self.writer.calls, 0)
            self.assertIn("مدرک کافی نیست", self.view("shortlist")[0])
            self.assertEqual(self.db.execute("SELECT count(*) FROM bot_post_copies").fetchone()[0], 0)
            draft = self.report("[Both] Verified workflow")
            with self.db:
                self.db.execute("UPDATE editorial_jobs SET rule_version=2")
            self.assertEqual(next(iter(post_desk.writing_batch(self.db, 123))), f"report_{draft}")
            self.assertIn(f"investigation:report:{draft}", self.actions("draft_queue:0"))
            self.assertIn("در انتظار نگارش", self.view("shortlist")[0])
            self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 3)
            self.assertTrue(post_desk.get_copy(self.db, draft)["telegram_fa"])
            self.assertIn("پیش‌نویس آماده است", self.view("shortlist")[0])
            self.assertIn("سقف روزانهٔ نگارش پر شده", self.view("draft_queue:0")[0])
            self.assertNotIn(f"investigation:report:{draft}", self.actions("draft_queue:0"))
            self.assertEqual(self.writer.calls, 1)

    async def test_requested_translation_precedes_background_retries(self):
        automatic = [self.report(f"[Both] Automatic {n}", incomplete=True) for n in range(3)]
        requested = self.report("[Both] Requested", incomplete=True)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO editorial_rules VALUES (2,'Useful','Marketing')")
            self.db.execute("UPDATE editorial_jobs SET rule_version=2")
            self.db.executemany("INSERT INTO bot_writing_retry VALUES (?,unixepoch())",
                                [(f"report_{job}",) for job in automatic])
        fresh = self.report("[Both] New automatic", incomplete=True)
        with self.db:
            self.db.execute("UPDATE editorial_jobs SET rule_version=2")
        claimed = post_desk.writing_batch(self.db, 123)
        self.assertEqual(len(claimed), 3)
        self.assertTrue({f"report_{fresh}", f"report_{requested}"} & claimed.keys())
        self.assertTrue(post_desk.request_copy(self.db, requested))
        morning = post_desk.utc_start(post_desk.time.time()) + 3600
        with patch("scout.post_desk.time", wraps=post_desk.time) as clock:
            clock.time.return_value = morning
            self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 3)
            self.assertTrue(post_desk.get_copy(self.db, requested)["title"])
            self.assertEqual(self.writer.calls, 1)

    async def test_uncertain_channel_delivery_is_never_retried(self):
        from unittest.mock import patch
        from scout import channel_posts
        job = self.report("Uncertain")
        await post_desk.prepare(self.db, 123, self.writer)
        bot = AsyncMock()
        bot.send_message.side_effect = TimeoutError
        with patch.dict("os.environ", SCOUT_PUBLIC_CHANNEL_ID="-100123456789"):
            _, _, text, token = channel_posts.preview(self.db, 123, job, "fa")
            for _ in range(2):
                with self.assertRaises(ScoutError):
                    await channel_posts.publish(bot, self.db, 123, job, "fa", token, text)
        bot.send_message.assert_awaited_once()

    async def test_legacy_telegram_draft_stays_visible_during_upgrade(self):
        self.report("[Telegram] Captions")
        await post_desk.prepare(self.db, 123, self.writer)
        with self.db:
            self.db.execute("UPDATE bot_post_copies SET result=json_remove(result,'$.telegram_fa','$.telegram_en')")
        body, keys = self.view("posts:Telegram:0:fa")
        self.assertIn("نمونهٔ متن آماده", body)
        self.assertIn("نسخهٔ کامل", body)
        self.assertFalse(any((b.callback_data or "").startswith("previewtg:")
                             for row in keys.inline_keyboard for b in row))

    async def test_writing_limit_owner_confirmation_and_shared_cap(self):
        from scout.bot_access import permitted
        self.report("First")
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 1)
        self.report("Second")
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 0)
        self.view("limit:writing:1:2")
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 0)
        self.view("limit:writing:1:2:apply")
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 1)
        self.view("limit:codex:8:5:apply")
        self.view("limit:codex:8:12:apply")
        self.assertEqual(Operations(self.db).settings()["codex_calls"], 5)
        self.assertTrue(permitted("admin", "limit:codex:5:12:apply"))
        self.assertFalse(permitted("editor", "limit:codex:5:12:apply"))
        self.assertFalse(permitted("editor", "channel_check"))
        self.view("limit:research_queue:0:5:apply")
        self.assertEqual(Operations(self.db).settings()["research_queue"], 5)

    async def test_writing_limit_upgrade_preserves_usage_and_allows_ninth_batch(self):
        import sqlite3
        import time
        start = post_desk.utc_start(time.time())
        self.db.executescript("""DROP TABLE bot_writing_limits;
            CREATE TABLE bot_writing_limits (
                id INTEGER PRIMARY KEY CHECK(id=1), batches INTEGER CHECK(batches BETWEEN 1 AND 8));
            INSERT INTO bot_writing_limits VALUES (1,8);""")
        with self.db:
            self.db.execute("INSERT INTO bot_writing_days VALUES (?)", (start,))
            self.db.executemany("INSERT INTO bot_extra_writing VALUES (?,?)", [(start, slot) for slot in range(2,9)])
        self.assertIn("limit:writing:8:16", self.actions("limit:writing"))
        self.assertEqual(tuple(post_desk.writing_limits(self.db, start)), (8,8))
        self.view("limit:writing:8:16")
        self.assertEqual(tuple(post_desk.writing_limits(self.db, start)), (8,8))
        self.view("limit:writing:8:16:apply")
        with self.assertRaises(ValueError):
            self.view("limit:writing:16:33:apply")
        with self.assertRaises(sqlite3.IntegrityError), self.db:
            self.db.execute("UPDATE bot_writing_limits SET batches=33")
        job = self.report("Ninth batch")
        self.assertEqual(await post_desk.prepare(self.db,123,self.writer), 1)
        self.assertTrue(post_desk.get_copy(self.db,job))
        self.assertEqual(tuple(post_desk.writing_limits(self.db,start)), (9,16))
        self.assertEqual(self.writer.calls,1)
        self.assertEqual(Operations(self.db).settings()["codex_calls"],8)

    async def test_evidence_request_limit_is_visible_and_editable(self):
        from scout.bot_access import permitted
        self.assertIn("درخواست منابع عمومی", self.view("daily_limits")[0])
        self.assertIn("صفحات ذخیره‌شده", self.view("limit:evidence")[0])
        self.view("limit:evidence:25:100")
        self.assertEqual(self.store.investigation.settings()["request_budget"], 25)
        self.view("limit:evidence:25:100:apply")
        self.view("limit:evidence:25:200:apply")
        self.assertEqual(self.store.investigation.settings()["request_budget"], 100)
        self.assertIn("درخواست منابع عمومی · 0/100", self.view("stats_activity:0")[0])
        self.assertTrue(permitted("admin", "limit:evidence:100:50:apply"))
        self.assertFalse(permitted("editor", "limit:evidence:100:50:apply"))

    async def test_cloudflare_image_queue_replay_preview_and_withdrawal(self):
        from scout import post_images
        from scout.bot_access import permitted, owner_context
        job = self.report("[Telegram] Local captions")
        await post_desk.prepare(self.db, 123, self.writer)
        self.assertIn(f"image_page:{job}:fa", [b.callback_data for row in self.view(f"posts:Telegram:{job}:fa")[1].inline_keyboard for b in row])
        self.assertIn("کلادفلر", self.view(f"image_page:{job}:fa")[0])
        fingerprint, _ = post_images.context(self.db, 123, job)
        token = post_images.token(fingerprint, None)
        config = {"account_id":"a"*32,"token":"fixture-token","free_confirmed":True}
        with patch.object(post_images, "credential", return_value=config):
            self.assertFalse(post_images.automatic(self.db))
            self.view(f"image_auto:{job}:fa:1")
            self.assertTrue(post_images.automatic(self.db))
            self.view(f"image_auto:{job}:fa:0")
            self.assertFalse(post_images.automatic(self.db))
            self.view(f"image_make:{job}:fa:{token}")
            self.view(f"image_make:{job}:fa:{token}")
        calls = []
        picture = b"\xff\xd8\xfffixture"
        def mocked_request(config, prompt):
            calls.append(prompt)
            return "ready", picture
        self.assertTrue(await post_images.process_one(self.db, {123}, config, request=mocked_request))
        self.assertFalse(await post_images.process_one(self.db, {123}, config, request=mocked_request))
        self.assertEqual(len(calls), 1)
        self.assertIn("Deep matte charcoal background (#0B0D12)", calls[0])
        self.assertIn("wordless minimalist editorial", calls[0])
        self.assertIn("Key verified details:\nCaptions", calls[0])
        self.assertEqual(post_images.used(self.db), 1)
        state, current = post_images.view(self.db, 123, job)
        self.assertEqual(state, "ready")
        self.assertEqual(post_images.image(self.db,123,job,current), picture)
        self.assertFalse(permitted("editor", f"image_make:{job}:fa:{current}"))
        self.assertTrue(post_images.queue(self.db,123,job,current))
        def broken_request(*args):
            raise RuntimeError("synthetic transport failure")
        self.assertTrue(await post_images.process_one(self.db,{123},config,request=broken_request))
        state, current = post_images.view(self.db,123,job)
        self.assertEqual(state,"failed")
        self.assertEqual(post_images.used(self.db),2)
        self.assertTrue(post_images.queue(self.db,123,job,current))
        self.store.investigation.decision(job, 123, "reject")
        self.assertFalse(await post_images.process_one(self.db,{123},config,request=mocked_request))
        with self.db:
            self.db.execute("UPDATE bot_image_calls SET started=started-86400")
        self.assertTrue(await post_images.process_one(self.db,{123},config,request=mocked_request))
        self.assertEqual(len(calls),1)
        self.assertEqual(post_images.record(self.db,job)["state"],"withdrawn")
        with self.assertRaises(ScoutError):
            post_images.image(self.db,123,job,current)

    async def test_cloudflare_image_automatic_cap_and_restart(self):
        from scout import post_images
        job = self.report("[Telegram] Local workflow")
        await post_desk.prepare(self.db,123,self.writer)
        post_images.initialize(self.db)
        self.assertTrue(post_images.auto_queue(self.db,{123}))
        self.assertFalse(post_images.auto_queue(self.db,{123}))
        now = __import__("time").time()
        self.db.executemany("INSERT INTO bot_image_calls(started,state) VALUES (?,'ready')", [(now,)]*post_images.DAILY_LIMIT)
        self.db.commit()
        config = {"free_confirmed":True}
        self.assertFalse(await post_images.process_one(self.db,{123},config,request=lambda *_: self.fail("No live call")))
        with self.db:
            self.db.execute("UPDATE bot_post_images SET state='running'")
        post_images.recover(self.db)
        self.assertEqual(post_images.record(self.db,job)["state"],"interrupted")
        self.assertFalse(post_images.auto_queue(self.db,{123}))

    async def test_channel_permission_check(self):
        from unittest.mock import patch
        from scout import channel_posts
        bot = AsyncMock()
        bot.get_chat.return_value.id = -100123456789
        bot.get_chat.return_value.type = "channel"
        bot.get_chat.return_value.username = "Fixture"
        bot.get_chat_member.return_value.status = "administrator"
        with patch.dict("os.environ", SCOUT_PUBLIC_CHANNEL_ID="-100123456789"):
            for permission in (False, True):
                bot.get_chat_member.return_value.can_post_messages = permission
                self.assertEqual((await channel_posts.check_access(bot))[1], permission)
            bot.get_chat_member.side_effect = TimeoutError
            self.assertFalse((await channel_posts.check_access(bot))[1])
        bot.send_message.assert_not_awaited()

    async def test_strategy_edits_are_confirmed_versioned_and_operator_only(self):
        from scout import strategy
        from scout.bot_access import permitted
        for action in ("strategy", "strategy:apply:1", "input:telegram", "archive_yes:1"):
            self.assertTrue(permitted("admin", action))
            self.assertFalse(permitted("editor", action))
        profiles = self.store.editorial.profiles
        with self.db:
            profiles.new_version("Tools", "Ads", "manual_edit", 1)
        number = strategy.propose(self.db, 123, "priorities", "ابزارهای رایگان")
        self.assertIn("ابزارهای رایگان", self.view(f"strategy:view:{number}")[0])
        self.assertEqual(profiles.active(), 2)
        with self.assertRaises(ScoutError):
            self.view(f"strategy:apply:{number}", 456)
        self.view(f"strategy:apply:{number}")
        self.assertEqual(profiles.active(), 3)
        with self.assertRaises(ScoutError):
            self.view(f"strategy:apply:{number}")
        self.view("strategy:restore:2:3")
        self.assertEqual(profiles.active(), 2)
        self.assertEqual(self.store.editorial.rules().priorities, "Tools")
        number = strategy.propose(self.db, 123, "telegram", "Keep it simple")
        self.view(f"strategy:apply:{number}")
        self.assertEqual(strategy.styles(self.db)["telegram"], "Keep it simple")
        self.assertNotEqual(strategy.styles(self.db)["x"], "Keep it simple")
        for key, value in (("evidence","strict"), ("usefulness","80"), ("relevance","85")):
            _, buttons = self.view(f"strategy:set:{key}:{value}")
            self.assertNotEqual(strategy.current(self.db, key), value)
            self.view(buttons.inline_keyboard[-2][0].callback_data)
            self.assertEqual(strategy.current(self.db, key), value)

    async def test_feed_archive_restore_and_interval(self):
        from scout.feed_store import FeedStore
        feeds = FeedStore(self.db)
        number = feeds.add("https://example.org/rss")
        feeds.authorize(number, "Synthetic", ai=True)
        feeds.enable(number, True)
        self.view(f"interval:web:{number}:6")
        self.assertEqual(feeds.source(number)["interval"], 21600)
        self.view(f"archive:{number}")
        self.assertTrue(feeds.source(number)["enabled"])
        self.view(f"archive_yes:{number}")
        self.assertFalse(feeds.source(number)["enabled"])
        self.view(f"feed_enable:{number}")
        self.assertFalse(feeds.source(number)["enabled"])
        self.view(f"restore_feed:{number}")
        self.assertFalse(feeds.source(number)["enabled"])
        self.view(f"feed_enable:{number}")
        self.assertTrue(feeds.source(number)["enabled"])


    async def test_questions_and_revision_approval_bound_to_owner_post_and_locale(self):
        from scout import draft_requests, channel_posts
        from scout.bot_access import permitted
        from unittest.mock import patch
        job = self.report("Question")
        await post_desk.prepare(self.db, 123, self.writer)
        original = post_desk.get_copy(self.db, job)
        _, keyboard = self.view("posts:Telegram:0:en")
        actions = [button.callback_data for row in keyboard.inline_keyboard for button in row]
        for kind in ("ask", "edit"):
            callback = next(b for b in actions if b and b.startswith("input:" + kind))
            self.assertTrue(permitted("admin", callback))
            self.assertFalse(permitted("editor", callback))
            action = callback.removeprefix("input:")
            number = draft_requests.submit(self.db, 123, action, "Explain the workflow")
            self.assertEqual(number, draft_requests.submit(self.db, 123, action, "Explain the workflow"))
            self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 0)
            with self.db:
                self.db.execute("DELETE FROM bot_writing_days")
            self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 1)
            body, _ = self.view(f"request:view:{number}")
            self.assertIn("Offline captions", body)
            self.assertEqual(post_desk.get_copy(self.db, job), original)
            with self.assertRaises(ScoutError):
                self.view(f"request:use:{number}", 456)
            if kind == "ask":
                with self.assertRaises(ScoutError):
                    self.view(f"request:use:{number}")
        with patch.dict("os.environ", SCOUT_PUBLIC_CHANNEL_ID="-100123456789"):
            _, _, shown, token = channel_posts.preview(self.db, 123, job, "en")
            self.view(f"request:use:{number}")
            bot = AsyncMock()
            with self.assertRaises(ScoutError):
                await channel_posts.publish(bot, self.db, 123, job, "en", token, shown)
            bot.send_message.assert_not_awaited()
        updated = post_desk.get_copy(self.db, job)
        self.assertEqual(updated.pop("telegram_en"), "Offline captions\n\nTry this locally.")
        original.pop("telegram_en")
        self.assertEqual(original, updated)
        with self.assertRaises(ScoutError):
            self.view(f"request:use:{number}")
        with self.assertRaises(ScoutError):
            draft_requests.submit(self.db, 123, action, "Stale card")

    async def test_legacy_telegram_edit_and_cancel(self):
        from scout import draft_requests
        job = self.report("[Telegram] Legacy")
        await post_desk.prepare(self.db, 123, self.writer)
        with self.db:
            self.db.execute("UPDATE bot_post_copies SET result=json_remove(result,'$.telegram_fa','$.telegram_en')")
            self.db.execute("DELETE FROM bot_writing_days")
        _, keys = self.view("posts:Telegram:0:en")
        action = next(b.callback_data for row in keys.inline_keyboard for b in row
                      if (b.callback_data or "").startswith("input:edit:")).removeprefix("input:")
        number = draft_requests.submit(self.db, 123, action, "Change tone")
        self.view(f"request:discard:{number}")
        self.assertFalse(any(k.startswith("request_") for k in post_desk.writing_batch(self.db, 123)))
        number = draft_requests.submit(self.db, 123, action, "More detail")
        self.assertEqual(await post_desk.prepare(self.db, 123, self.writer), 1)
        self.view(f"request:use:{number}")
        self.assertIn("Try this locally.", self.view("posts:Telegram:0:en")[0])
        self.assertIn("Try local captions", post_desk.get_copy(self.db, job)["en"])


    async def test_ask_button_through_telegram_dispatcher(self):
        from datetime import UTC, datetime
        from unittest.mock import patch
        from aiogram import Bot
        from aiogram.types import CallbackQuery, Chat, Message, Update, User
        from scout.bot import make_dispatcher
        job = self.report("[Both] Captions")
        await post_desk.prepare(self.db, 123, self.writer)
        _, keys = self.view("posts:X:0:en")
        action = next(b.callback_data for row in keys.inline_keyboard for b in row
                      if (b.callback_data or "").startswith("input:ask:"))
        bot = Bot("1000:synthetic")
        self.addAsyncCleanup(bot.session.close)
        dispatcher = make_dispatcher(self.store.control, 1000, frozenset({123}))
        sender = User(id=123, first_name="Owner", is_bot=False)
        origin = User(id=1000, first_name="Scout", is_bot=True)
        chat = Chat(id=123, type="private")
        prompt = Message(message_id=7, date=datetime.now(UTC), chat=chat, from_user=origin, text="Question")
        query = CallbackQuery(id="123", from_user=sender, chat_instance="fixture", data=action, message=prompt)
        reply = Message(message_id=8, date=datetime.now(UTC), chat=chat, from_user=sender,
                        text="What is supported?", reply_to_message=prompt)
        with patch.object(Bot, "__call__", AsyncMock(return_value=prompt)) as api:
            await dispatcher.feed_update(bot, Update(update_id=1, callback_query=query))
            await dispatcher.feed_update(bot, Update(update_id=2, message=reply))
        self.assertTrue(api.await_args.args[0].protect_content)
        row = self.db.execute("SELECT job,field,state FROM draft_requests").fetchone()
        self.assertEqual(tuple(row), (job, "en", "pending"))


    def actions(self, action):
        return [b.callback_data for row in self.view(action)[1].inline_keyboard
                for b in row if b.callback_data]

    async def test_live_activity_and_decision_history(self):
        from scout.operations import scheduled_activity
        from scout.bot_access import role_context
        self.store.control.set_language(123, "en")
        self.assertIn("stats_activity:0", self.actions("settings"))
        with scheduled_activity(self.db) as stage:
            stage("editorial review")
            self.assertIn("editorial review", self.view("stats_activity:0")[0])
            job = self.report("[Both] Local captions")
            candidate = self.db.execute("SELECT editorial_id FROM investigation_jobs WHERE id=?", (job,)).fetchone()[0]
            stage("Codex limit reached", finished=True)
        discarded = editorial_result(self.store, "[Both] Synthetic weak pitch", 30)
        with self.db:
            self.db.execute("UPDATE editorial_results SET evaluation=json_set(evaluation,'$.next_action','discard') WHERE job_id=?",(discarded,))
        body, keys = self.view("stats_activity:0")
        self.assertIn("Codex limit reached", body)
        self.assertIn("2 evaluated", body)
        self.assertIn("Rejected 1", body)
        self.assertIn("All claims supported 1", body)
        self.assertIn("Private deliveries · 1", body)
        self.assertIn(f"candidate:{discarded}", self.actions("stats_results:0:discard:0"))
        self.assertIn(f"candidate:{candidate}", self.actions("stats_results:0:shortlist:0"))
        self.assertIn(f"investigation:report:{job}", self.actions("stats_results:0:research:0"))
        self.assertIn("During run", self.view("stats_runs")[0])
        self.assertNotIn(f"candidate:{candidate}", self.actions("stats_results:1:shortlist:0"))
        with self.db:
            self.db.execute("UPDATE editorial_inputs SET provenance='authorized_feed' WHERE id=(SELECT input_id FROM editorial_jobs WHERE id=?)",(discarded,))
        token = role_context.set("admin")
        try:
            self.assertNotIn(f"candidate:{discarded}", self.actions("stats_results:0:discard:0"))
        finally:
            role_context.reset(token)
        self.store.control.set_language(123, "fa")
        self.assertIn("فعالیت زنده", self.view("stats_activity:0")[0])

    def test_plain_telegram_draft_receives_channel_style(self):
        from scout import channel_posts
        value = {"provenance":"independent_fixture","result":json.dumps({
            "telegram_fa":"زیرنویس محلی\n\nروش: یک فایل باز کنید.\n\n- صدا را انتخاب کنید.\n\nنکته: سرعت بررسی نشده است."
        })}
        text = channel_posts.draft(value, "https://example.org/docs", "telegram_fa")
        self.assertTrue(text.startswith("🔹 زیرنویس محلی"))
        self.assertIn("🔹 صدا را انتخاب کنید.",text)
        self.assertNotIn("https://example.org/docs",text)
        self.assertTrue(text.endswith("@TheMissAI"))
        spans = [(e.type,text.encode("utf-16-le")[2*e.offset:2*(e.offset+e.length)].decode("utf-16-le")) for e in text.entities]
        self.assertIn(("bold","روش:"),spans)
        self.assertIn(("blockquote","نکته: سرعت بررسی نشده است."),spans)
        rendered = channel_posts.render("Title\n\nNote: **important** and `command`.")
        self.assertNotIn("**",rendered)
        self.assertNotIn("`",rendered)
        self.assertIn("code",[entity.type for entity in rendered.entities])

    async def test_menu_hub_exposes_statistics_and_context_actions(self):
        from scout.bot import menu_reply
        from scout.bot_access import Team, permitted
        from scout.feed_store import FeedStore
        from scout.store import Channel
        from scout.x_sources import XSources
        from scout.x_quota import XQuota
        Team(self.db).initialize()
        self.store.select_source(Channel(321,"Fixture","fixture"),0)
        feeds=FeedStore(self.db)
        feed=feeds.add("https://example.org/feed")
        feeds.authorize(feed,"Synthetic authorized feed",ai=False)
        feeds.enable(feed,True)
        source=XSources(self.db).add("fixture")
        XQuota(self.db).configure("free","fixture","free",3,approve=True)
        self.assertIn("statistics",self.actions("settings"))
        self.assertIn("reports_home",self.actions("settings"))
        for root in ("statistics","stats_week","stats_sources","stats_projects:0",
                     "stats_queues","stats_editorial:0","stats_xquota"):
            body,keys=self.view(root)
            self.assertTrue(body)
            self.assertTrue(keys.inline_keyboard)
            self.assertFalse(permitted("editor",root))
        for kind,identifier in (("tg",321),("web",feed),("x",source)):
            link=f"source_stats:{kind}:{identifier}:0"
            self.assertIn(link,self.actions(f"stats_sources:{kind}:0"))
            self.assertIn(f"stats_sources:{kind}:0",self.actions(link))
        self.assertIn(f"history:tg:321",self.actions("source:321"))
        self.assertIn(f"history:web:{feed}",self.actions(f"feed:{feed}"))
        self.assertIn(f"input:history:web:{feed}",self.actions(f"history:web:{feed}"))
        for _ in range(2):
            menu_reply(self.store.control,123,"history:tg:321","5","same-request")
        self.assertEqual(self.db.execute("SELECT count(*) FROM telegram_backfill_jobs").fetchone()[0],1)
        menu_reply(self.store.control,123,f"history:web:{feed}","5","feed-request")
        self.assertEqual(feeds.source(feed)["backfill_limit"],5)
        self.view(f"x_budget:{source}:free")
        self.assertEqual(XSources(self.db).inspect(source)["account"],"free")
        self.view(f"x_budget:{source}:off")
        self.assertIsNone(XSources(self.db).inspect(source)["account"])
        self.assertIn("input:team_member",self.actions("team"))
        self.assertIn("input:limit_custom:codex:8", self.actions("limit:codex"))
        _,confirmation=menu_reply(self.store.control,123,"limit_custom:codex:8","7","limit")
        self.assertIn("limit:codex:8:7:apply",[b.callback_data for row in confirmation.inline_keyboard for b in row])
        self.assertEqual(Operations(self.db).settings()["codex_calls"],8)
        self.assertIn("input:x_new",self.actions("desk"))
        self.assertIn("input:add_lead",self.actions("add_idea"))
        job=self.report("[Both] Captions")
        self.assertIn(f"evidence_add:{job}",self.actions(f"investigation:report:{job}"))
        claim=f"inspect_claim:{job}:1:Telegram:en"
        self.assertIn(claim,self.actions(f"inspect:{job}:Telegram:en"))
        self.assertIn(f"posts:Telegram:{job}:en",self.actions(claim))
        self.assertIn(f"input:evidence:{job}:official",self.actions(f"evidence_add:{job}"))
        for _ in range(2):
            menu_reply(self.store.control,123,f"evidence:{job}:official","https://example.org/additional","same-evidence")
        self.assertEqual(self.db.execute("SELECT count(*) FROM research_url_approvals").fetchone()[0],1)

    async def test_menu_reply_dispatch_and_stale_x_edit(self):
        from datetime import UTC,datetime
        from unittest.mock import patch
        from aiogram import Bot
        from aiogram.types import CallbackQuery,Chat,Message,Update,User
        from scout.bot import make_dispatcher,menu_reply
        from scout.x_publish import Drafts
        bot=Bot("1000:synthetic")
        self.addAsyncCleanup(bot.session.close)
        dispatcher=make_dispatcher(self.store.control,1000,frozenset({123}))
        sender=User(id=123,first_name="Owner",is_bot=False)
        origin=User(id=1000,first_name="Scout",is_bot=True)
        chat=Chat(id=123,type="private")
        prompt=Message(message_id=7,date=datetime.now(UTC),chat=chat,from_user=origin,text="Draft")
        query=CallbackQuery(id="1",from_user=sender,chat_instance="fixture",data="input:x_new",message=prompt)
        reply=Message(message_id=8,date=datetime.now(UTC),chat=chat,from_user=sender,text="A useful draft",reply_to_message=prompt)
        with patch.object(Bot,"__call__",AsyncMock(return_value=prompt)) as api:
            await dispatcher.feed_update(bot,Update(update_id=1,callback_query=query))
            await dispatcher.feed_update(bot,Update(update_id=2,message=reply))
        self.assertTrue(api.await_args.args[0].protect_content)
        row,=self.db.execute("SELECT id,version,state,text FROM x_publish_drafts").fetchall()
        self.assertEqual((row["state"],row["text"]),("draft","A useful draft"))
        action=f"x_edit:{row['id']}:{row['version']}"
        menu_reply(self.store.control,123,action,"A revised draft","edit")
        self.assertEqual(Drafts(self.db).get(123,row["id"])["text"],"A revised draft")
        with self.assertRaises(ScoutError):
            menu_reply(self.store.control,123,action,"Outdated draft","edit-replay")

    async def test_inbox_navigation_manual_revision_and_notices(self):
        from scout import draft_requests, inbox
        from scout.bot_access import permitted
        job = self.report("[Both] Captions")
        await post_desk.prepare(self.db, 123, self.writer)
        self.assertIn("box:review:0", self.actions("inbox"))
        self.assertIn(f"backpost:{job}", self.actions("box:review:0"))
        card = f"posts:Telegram:{job}:en"
        self.assertIn(card, self.actions(f"inspect:{job}:Telegram:en"))
        for folder in ("saved", "archived", "active"):
            action = f"move:{folder}:{job}:Telegram:en"
            self.assertTrue(permitted("admin", action))
            self.assertFalse(permitted("editor", action))
            self.view(action)
            section = "review" if folder == "active" else folder
            self.assertIn(f"backpost:{job}", self.actions(f"box:{section}:0"))
            if folder == "archived":
                self.assertNotIn(f"backpost:{job}", self.actions("box:review:0"))
        for kind in ("manual", "ask"):
            action = next(a for a in self.actions(card) if a.startswith(f"input:{kind}:"))
            number = draft_requests.submit(self.db,123,action[6:],"Changed title\n\nTry this locally.")
            self.assertIn(f"request:view:{number}", self.actions("box:requests:0"))
            self.assertIsNone(inbox.claim(self.db, {123}))
            if kind == "manual":
                self.assertNotIn("Changed title", self.view(card)[0])
                self.view(f"request:use:{number}")
                self.assertIn("Changed title", self.view(card)[0])
                self.assertEqual(self.writer.calls, 1)
        with self.db:
            self.db.execute("DELETE FROM bot_writing_days")
        await post_desk.prepare(self.db,123,self.writer)
        notice = inbox.claim(self.db, {123})
        self.assertEqual((notice.id,notice.state), (number,"answer"))
        inbox.finish(self.db,number,"sent")
        inbox.initialize(self.db)
        self.assertIsNone(inbox.claim(self.db, {123}))

    async def test_search_and_paging(self):
        from scout.bot import search_reports, PAGE_SIZE
        first = self.report("Unique workflow")
        for i in range(PAGE_SIZE):
            self.report(f"Other post {i}")
        self.assertIn("investigation:list:done:1", self.actions("investigation:list:done"))
        action = f"investigation:report:{first}"
        self.assertIn(action,self.actions("investigation:list:done:1"))
        for query in ("unique", f"#{first}"):
            self.assertEqual(search_reports(self.db,query)[1].inline_keyboard[0][0].callback_data,action)

    async def test_x_preview_reuses_draft_and_blocks_old_copy(self):
        from scout import inbox, draft_requests
        from unittest.mock import patch
        job = self.report("[X] Captions")
        await post_desk.prepare(self.db,123,self.writer)
        card = f"posts:X:{job}:en"
        preview = next(a for a in self.actions(card) if a.startswith("previewx:"))
        with patch.dict("os.environ",SCOUT_X_PUBLISH_CONNECTION="synthetic"):
            for _ in range(2):
                body,keys = self.view(preview)
                self.assertIn("Try local captions",body)
                self.assertFalse(any((button.callback_data or "").startswith("x_publish:")
                                     for row in keys.inline_keyboard for button in row))
        draft, = self.db.execute("SELECT id FROM x_publish_drafts").fetchall()
        inbox.check_x_preview(self.db,123,draft[0])
        action = next(a for a in self.actions(card) if a.startswith("input:manual:"))
        number = draft_requests.submit(self.db,123,action[6:],"Changed title")
        self.view(f"request:use:{number}")
        with self.assertRaises(ScoutError):
            inbox.check_x_preview(self.db,123,draft[0])

    async def test_publication_history_shows_unconfirmed_without_retry_and_legacy_receipts(self):
        from scout import channel_posts,publication_history
        from unittest.mock import patch
        job = self.report("[Telegram] Captions")
        await post_desk.prepare(self.db,123,self.writer)
        with patch.dict("os.environ",SCOUT_PUBLIC_CHANNEL_ID="-100123456789"):
            _, _, text, token = channel_posts.preview(self.db,123,job,"en")
            bot = AsyncMock()
            bot.send_message.side_effect = TimeoutError
            for _ in range(2):
                with self.assertRaises(ScoutError):
                    await channel_posts.publish(bot,self.db,123,job,"en",token,text)
            bot.send_message.assert_awaited_once()
        record, = publication_history.entries(self.db,123)
        self.assertEqual(record["state"],"uncertain")
        self.assertIn(f"receipt:Telegram:{record['id']}",self.actions("published:uncertain:0"))
        self.assertNotIn(f"receipt:Telegram:{record['id']}",self.actions("published:Telegram:0"))
        with self.db:
            self.db.execute("UPDATE channel_posts SET message=10")
        record, = publication_history.entries(self.db,123)
        self.assertEqual(record["state"],"published")
        self.assertIsNone(record["text"])
        self.assertIsNone(record["confirmed_at"])

    def test_publication_links_are_owner_scoped_and_deduplicated_without_requests(self):
        from scout import publication_history
        for url in ("https://x.com/The_MissAI/status/123", "https://twitter.com/the_missai/status/123?s=20",
                    "https://t.me/TheMissAI/44", "https://t.me/TheMissAI/44?foo=bar"):
            publication_history.record_link(self.db,123,url)
        with self.assertRaises(ValueError):
            publication_history.record_link(self.db,123,"https://x.com/other/status/123")
        records = publication_history.entries(self.db,123)
        self.assertEqual(len(records),2)
        self.assertTrue(all(r["state"]=="recorded" for r in records))
        self.assertEqual(publication_history.entries(self.db,456),[])
        self.assertEqual(len([a for a in self.actions("published:0") if a.startswith("receipt:Manual:")]),2)
        self.assertIn("input:published_link",self.actions("published:0"))

    async def test_x_rechecks_after_account_lookup(self):
        from scout import inbox, channel_posts
        from scout.x_publish import Drafts
        from unittest.mock import Mock, patch
        job = self.report("[X] Captions")
        await post_desk.prepare(self.db,123,self.writer)
        row, url = post_desk.ready_reports(self.db,123)[0]
        draft = inbox.x_preview(self.db,123,job,"en",channel_posts.draft(row,url,"en"))
        api = Mock()

        async def lookup(callback):
            self.assertEqual(callback, api.identity)
            self.store.investigation.decision(job,123,"reject")
            return "account"

        with patch("scout.x_publish.asyncio.to_thread", lookup), self.assertRaises(ScoutError):
            await Drafts(self.db).approve(123,draft["id"],1,lambda _: (api,"account"))
        api.publish.assert_not_called()
        self.assertEqual(Drafts(self.db).get(123,draft["id"])["state"],"draft")

    async def test_ready_posts_stay_on_the_selected_platform(self):
        first = self.report("[Both] Captions")
        second = self.report("[Telegram] Background removal")
        await post_desk.prepare(self.db, 123, self.writer)
        self.assertEqual(self.actions("ready:X")[:1], [f"posts:X:{first}:fa"])
        self.assertEqual(self.actions("ready:Telegram")[:2],
                         [f"posts:Telegram:{second}:fa", f"posts:Telegram:{first}:fa"])
        text, _ = self.view(f"posts:Telegram:{first}:en")
        self.assertIn("Local workflow", text)
        self.assertIn(f"posts:Telegram:{second}:en", self.actions(f"posts:Telegram:{first}:en"))
        self.assertIn(f"posts:Telegram:{first}:en", self.actions(f"inspect:{first}:Telegram:en"))
        self.assertIn(f"posts:X:{first}:fa", self.actions(f"backpost:{first}"))
        with self.db:
            self.db.execute("UPDATE bot_post_copies SET result=json_remove(result,'$.telegram_fa','$.telegram_en') WHERE job_id=?", (second,))
        self.assertEqual(self.actions("ready:Telegram")[0], f"posts:Telegram:{first}:fa")
        self.assertNotIn(f"posts:Telegram:{second}:en", self.actions(f"posts:Telegram:{first}:en"))

    async def test_follow_up_reuses_one_draft_and_previous_text_can_be_restored(self):
        from scout import draft_requests
        job = self.report("[Both] Captions")
        await post_desk.prepare(self.db, 123, self.writer)
        card = f"posts:Telegram:{job}:en"
        original = post_desk.get_copy(self.db, job)
        ask = next(a[6:] for a in self.actions(card) if a.startswith("input:ask:"))
        first = draft_requests.submit(self.db, 123, ask, "What are the limits?")
        with self.db:
            self.db.execute("DELETE FROM bot_writing_days")
        await post_desk.prepare(self.db, 123, self.writer)
        edit = f"follow:edit:{first}"
        self.assertIn("input:" + edit, self.actions(f"request:view:{first}"))
        with self.assertRaises(ScoutError):
            draft_requests.submit(self.db, 456, edit, "Make it shorter.")
        second = draft_requests.submit(self.db, 123, edit, "Make it shorter.")
        work = post_desk.writing_batch(self.db, 123)[f"request_{second}"]
        self.assertEqual(work["conversation"][0]["request"], "What are the limits?")
        self.assertIn("Offline captions", work["conversation"][0]["response"])
        self.assertEqual(work["draft"], original["telegram_en"])
        with self.db:
            self.db.execute("DELETE FROM bot_writing_days")
        await post_desk.prepare(self.db, 123, self.writer)
        third = draft_requests.submit(self.db, 123, f"follow:edit:{second}", "Try a different opening.")
        self.assertIn(f"alternative:{third}:1", self.actions(f"request:view:{third}"))
        self.assertIn("Offline captions", self.view(f"alternative:{third}:1")[0])
        self.view(f"alternative:{third}:1:use")
        self.assertNotEqual(post_desk.get_copy(self.db, job), original)
        history = f"versions:{job}:telegram_en"
        self.assertIn(history, self.actions(card))
        previous = self.actions(history)[0]
        restore = self.actions(previous)[0]
        self.view(restore)
        self.assertEqual(post_desk.get_copy(self.db, job), original)
        with self.assertRaises(ScoutError):
            self.view(restore)
        self.assertEqual(self.writer.calls, 3)

    async def test_recurring_saved_edits_suggest_an_owner_approved_style(self):
        from scout import draft_requests, strategy, style_learning
        from scout.bot_access import permitted, role_context
        first = self.report("[Telegram] Captions")
        second = self.report("[Telegram] Background removal")
        await post_desk.prepare(self.db, 123, self.writer)
        original_styles = strategy.styles(self.db)
        original_profile = self.store.editorial.rules().version
        long_copy = "A documented workflow\n\n" + "A practical detail for the reader. " * 12
        with self.db:
            self.db.execute("UPDATE bot_post_copies SET result=json_set(result,'$.telegram_en',?)",
                            (long_copy.strip(),))
        for job in (first, second):
            card = f"posts:Telegram:{job}:en"
            edit = next(a[6:] for a in self.actions(card) if a.startswith("input:manual:"))
            number = draft_requests.submit(self.db,123,edit,"Try it locally.\n\nUse a short clip.")
            if job == second:
                self.assertFalse(style_learning.suggestions(self.db,123))
            self.view(f"request:use:{number}")
        self.assertEqual(strategy.styles(self.db),original_styles)
        self.assertEqual(list(style_learning.suggestions(self.db,123)),["telegram_en"])
        self.assertFalse(style_learning.suggestions(self.db,456))
        apply = self.actions("strategy:edits:telegram_en")[0]
        self.assertTrue(permitted("admin",apply))
        self.assertFalse(permitted("editor",apply))
        role = role_context.set("editor")
        try:
            with self.assertRaises(ScoutError):
                self.view(apply)
        finally:
            role_context.reset(role)
        restore = self.actions(self.actions(f"versions:{second}:telegram_en")[0])[0]
        self.view(restore)
        with self.assertRaises(ScoutError):
            self.view(apply)
        self.assertFalse(style_learning.suggestions(self.db,123))
        card = f"posts:Telegram:{second}:en"
        edit = next(a[6:] for a in self.actions(card) if a.startswith("input:manual:"))
        number = draft_requests.submit(self.db,123,edit,"Try it locally.\n\nUse a short clip.")
        self.view(f"request:use:{number}")
        self.view(self.actions("strategy:edits:telegram_en")[0])
        styles = strategy.styles(self.db)
        self.assertEqual(styles["x"],original_styles["x"])
        self.assertIn("For English drafts from edits: Keep drafts shorter",styles["telegram"])
        self.assertEqual(self.store.editorial.rules().version, original_profile)
        self.assertFalse(style_learning.suggestions(self.db,123))
        self.assertEqual(self.writer.calls,1)
