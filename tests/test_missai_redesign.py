"""Tests for Miss AI redesign: X Premium CSV import, traction gates, official evidence, copy limits, and bot UX."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from scout import post_desk, post_images
from scout.bot import callback_view
from scout.bot_language import language_context
from scout.feed_store import FeedStore
from scout.project_discovery import ProjectBacklog, ProjectDiscovery
from scout.project_self_review import ProjectDocuments, urls
from scout.providers import MISS_AI_DEPRIORITIES, MISS_AI_PRIORITIES, Evaluation, Usage
from scout.public_research import DEFAULT_ALLOWED_HOSTS
from scout.recommendations import Recommendations
from scout.store import open_store
from scout.x_analytics_import import is_main_post, load_x_analytics_csv
from test_operations import editorial_result, report_for
from test_scheduled_feeds import FixtureDrix, daily


class MissAIRedesignTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        self.store = self.enterContext(open_store(self.root / "scout.sqlite3"))
        self.db = self.store.db

    def test_x_premium_csv_import_filters_replies_and_boosts_winners(self):
        csv_file = self.root / "analytics.csv"
        csv_file.write_text(
            "Post id,Date,Post text,Post Link,Impressions,Likes,Engagements,Bookmarks,Shares,New follows,Replies,Reposts\n"
            "1001,\"Wed, Nov 25, 2026\",\"مدل DeepSeek V4.1 Flash بدون سانسور رایگانه 😳 • کانتکست ۱ میلیون توکنی\",https://x.com/The_MissAI/status/1001,73035,886,3200,1136,50,59,12,72\n"
            "1002,\"Wed, Nov 25, 2026\",\"لینکشو گذاشتم کامنت اول\",https://x.com/The_MissAI/status/1002,400,0,5,0,0,0,0,0\n"
            "1003,\"Wed, Nov 25, 2026\",\"deepseek.com\",https://x.com/The_MissAI/status/1003,1200,4,20,10,0,1,0,0\n"
            "1004,\"Thu, Nov 26, 2026\",\"DeepSeek V4.1 Flash بدون سانسور نسخه معمولی برای تست API\",https://x.com/The_MissAI/status/1004,420,10,25,5,0,0,0,1\n",
            encoding="utf-8-sig",
        )
        self.assertFalse(is_main_post("لینکشو گذاشتم کامنت اول"))
        self.assertFalse(is_main_post("deepseek.com"))
        payload = load_x_analytics_csv(csv_file)
        self.assertEqual([p["id"] for p in payload["posts"]], ["1001", "1004"])
        self.assertEqual(payload["posts"][0]["metrics"]["bookmarks"], 1136)
        self.assertIn("DeepSeek", payload["posts"][0]["entities"])

        res = self.store.editorial.memory.import_x(payload, allow_analytics_merge=True)
        self.assertEqual(res["new_posts"], 2)
        self.assertEqual(res["metric_changes"], 2)

        # Re-importing with updated metrics merges without conflict error even if text differs slightly.
        payload["posts"][0]["text"] = "DeepSeek V4.1 Flash updated display text"
        payload["posts"][0]["metrics"]["views"] = 80000
        payload["collected_at"] = "2026-12-26T00:00:00+00:00"
        merged = self.store.editorial.memory.import_x(payload, allow_analytics_merge=True)
        self.assertEqual(merged["new_posts"], 0)
        self.assertEqual(merged["metric_changes"], 2)

        # High-bookmark winner ranks first when lexical match is tied.
        ctx = self.store.editorial.memory.retrieve("DeepSeek V4.1 Flash بدون سانسور", limit=2, budget=600)
        self.assertIsNotNone(ctx)
        self.assertIn("کانتکست", ctx["examples"][0]["excerpt"])

    async def test_github_traction_gate_rejects_weak_repos_and_accepts_apache_high_star(self):
        weak = "https://github.com/fixture/tiny-linter"
        strong = "https://github.com/fixture/popular-video-ai"
        rev = "b" * 40
        _, readme = urls(strong, rev)
        projects = ProjectDiscovery(self.db, {}, telegram=(), x=())
        projects._remember([("web", weak), ("web", strong)])
        fetch = AsyncMock(side_effect=[
            {"revision": rev, "stars": 2400, "archived": False, "fork": False, "license": "Apache-2.0"},
            {"url": readme, "text": "# Popular Video AI\nFree local AI video generation workflow with offline inference."},
            {"revision": rev, "stars": 12, "archived": False, "fork": False, "license": "MIT"},
        ])
        docs = ProjectDocuments(self.db, fetch)
        self.assertEqual(await docs.verify_one(projects.catalog), "eligible")
        self.assertEqual(await docs.verify_one(projects.catalog), "low_traction")
        self.assertNotIn(weak, projects.catalog)
        self.assertIn(strong, projects.catalog)

    async def test_explicit_operator_request_bypasses_star_floor(self):
        niche = "https://github.com/fixture/custom-tool"
        rev = "c" * 40
        _, readme = urls(niche, rev)
        projects = ProjectDiscovery(self.db, {}, telegram=(), x=())
        projects._remember([("web", niche)])
        backlog = ProjectBacklog(self.db)
        key = backlog.rows()[0]["key"]
        backlog.queue(123, key)
        fetch = AsyncMock(side_effect=[
            {"revision": rev, "stars": 5, "archived": False, "fork": False, "license": "MIT"},
            {"url": readme, "text": "# Custom AI Tool\nLocal AI workflow for video subtitles."},
        ])
        docs = ProjectDocuments(self.db, fetch)
        self.assertEqual(await docs.verify_one(projects.catalog), "eligible")

    def test_expanded_official_hosts_unlock_hot_news_verification(self):
        for host in ("huggingface.co", "deepseek.com", "kimi.ai", "qwen.ai", "anthropic.com", "blog.google"):
            self.assertIn(host, DEFAULT_ALLOWED_HOSTS)
        feeds = FeedStore(self.db)
        drix = feeds.add(daily.DRIX)
        feeds.authorize(drix, "Fixture", ai=True)
        feeds.enable(drix, True)
        config = {"source_id": drix, "grant_id": 1, "began": 0}
        run = daily.ScheduledReview(self.store, {"Run": FixtureDrix}, config, self.root, {}, {})
        row = {
            "feed": daily.DRIX,
            "url": "https://blogs.drix10.com/articles/news/kimi",
            "candidate": None,
            "text": json.dumps({
                "name": "[Both] Kimi K3.2 Flash launch",
                "summary": "Kimi K3.2 Flash with 1M context.",
                "sources": [{"url": "https://kimi.ai/blog/k32-flash", "kind": "public"}],
            }),
        }
        provider, can_verify = run.evidence(row)
        self.assertTrue(can_verify)
        self.assertTrue(provider.allows("https://kimi.ai/blog/k32-flash"))
        # Drix10 AI filter drops non-AI geopolitics while keeping AI releases.
        self.assertFalse(daily.DRIX_AI_TOPIC.search("Turkiye transfers ownership of S-400 defence systems"))
        self.assertTrue(daily.DRIX_AI_TOPIC.search("Kimi K3.2 Flash launch with 1M context"))
        # Official announcement attribution is accepted by post_desk.
        self.assertEqual(
            post_desk.attribution({
                "provenance": "authorized_feed",
                "attribution": json.dumps({
                    "author": "Hugging Face",
                    "canonical_url": "https://huggingface.co/blog/lfm3",
                    "license": "official_announcement",
                }),
            }),
            "Hugging Face · https://huggingface.co/blog/lfm3",
        )

    def test_copy_limits_image_aspect_and_miss_ai_rules(self):
        self.assertLessEqual(len(MISS_AI_PRIORITIES), 1500)
        self.assertLessEqual(len(MISS_AI_DEPRIORITIES), 1500)
        self.assertEqual((post_images.IMAGE_WIDTH, post_images.IMAGE_HEIGHT), (1024, 576))
        self.assertIn("MISS AI", post_images.COVER_STYLE)
        self.assertIn("#0B0D12", post_images.COVER_STYLE)
        self.assertIn("wordless", post_images.CLOUDFLARE_FALLBACK_STYLE)
        # X copy up to 275 chars is now valid, and tech names like Node.js / llama.blood / CLAUDE.md are not false-flagged as URLs.
        persian_x = "مدل DeepSeek V4.1 Flash بدون سانسور رایگانه 😳\n• کانتکست ۱ میلیون توکنی\n• قابل استفاده با Node.js و llama.blood و CLAUDE.md\n• سهمیه روزانه رایگان بدون کارت بانکی\nهمین الان ذخیره‌اش کن 👀"
        self.assertTrue(post_desk.valid_text(persian_x, 280, persian=True))
        self.assertFalse(post_desk.valid_text("لینک ابزار example.com رو ببین", 280, persian=True))

        # X provider expands t.co links using tweet entities when available.
        from scout.x_provider import _parse_post
        post, _ = _parse_post({
            "id": "1234567890",
            "author": {"id": "42", "userName": "yanstd88"},
            "text": "Check repo https://t.co/abc123",
            "createdAt": "2026-12-25T12:00:00Z",
            "entities": {"urls": [{"url": "https://t.co/abc123", "expanded_url": "https://github.com/alibaba/open-code-review"}]},
        }, "yanstd88")
        self.assertIn("https://github.com/alibaba/open-code-review", post.text)

    async def test_streamlined_home_ranked_picks_and_x_reply_copy_buttons(self):
        post_desk.initialize(self.db)
        self.store.editorial.set_enabled(True)
        self.store.investigation.set_enabled(True)
        with self.db:
            self.store.editorial.profiles.new_version(MISS_AI_PRIORITIES, MISS_AI_DEPRIORITIES, "manual_edit", 1)
        low_id = editorial_result(self.store, "[Both] Low score tool", 76)
        high_id = editorial_result(self.store, "[Both] Hot free AI tool", 96)
        with language_context(self.store.control, 123):
            text, markup = callback_view(self.store.control, "shortlist", user_id=123)
        # Higher-scored item should rank above lower-scored item even if admitted earlier/later.
        self.assertLess(text.index("Hot free AI tool"), text.index("Low score tool"))

        # Ready X card exposes both Copy X (no link) and Copy Reply 1 buttons.
        outbox = Recommendations(self.db)
        outbox.subscribe(123, True)
        research = self.store.investigation
        job, _ = research.request_editorial(high_id, None)
        work = research.take("mock")
        report = report_for(work)
        report["claims"] = report["claims"][:1]
        report["questions"] = []
        report["next_action"] = "review"
        research.complete(work, report, 4)
        outbox.finish(outbox.claim(frozenset({123})).id, "sent")
        with self.db:
            self.db.execute(
                "INSERT INTO bot_post_copies(job_id,requested_at,attempted_at,result) VALUES (?,1,1,?)",
                (job, json.dumps({
                    "title": "ابزار رایگان هوش مصنوعی", "summary": "خلاصه", "benefit": "فایده", "caveats": "نکته",
                    "claims": [{"text": "ادعا", "reason": "دلیل"}],
                    "fa": "ابزار رایگان هوش مصنوعی 🤯\n• بدون کارت بانکی\nهمین الان ذخیره‌اش کن 👀",
                    "en": "Free AI tool 🤯\n• No credit card needed",
                    "telegram_fa": "🔥 ابزار رایگان\n\nتوضیح کامل",
                    "telegram_en": "🔥 Free tool\n\nFull guide",
                }, ensure_ascii=False)),
            )
        _, keys = callback_view(self.store.control, f"posts:X:{job}:fa", user_id=123)
        copy_texts = [b.copy_text.text for row in keys.inline_keyboard for b in row if getattr(b, "copy_text", None)]
        self.assertIn("ابزار رایگان هوش مصنوعی 🤯\n• بدون کارت بانکی\nهمین الان ذخیره‌اش کن 👀", copy_texts)
        self.assertIn("https://example.org/docs", copy_texts)
        callbacks = [b.callback_data for row in keys.inline_keyboard for b in row if b.callback_data]
        hookier = next(cb for cb in callbacks if cb.startswith("quick_edit:hookier:"))
        shorter = next(cb for cb in callbacks if cb.startswith("quick_edit:shorter:"))
        self.assertTrue(hookier and shorter)
        # 1-tap Hookier queues a draft rewrite request immediately without typing.
        req_body, _ = callback_view(self.store.control, hookier, user_id=123)
        self.assertTrue(req_body)
        # Telegram draft card exposes 1-tap Next Free Slot & More tools (with Copy Telegram inside).
        _, tg_keys = callback_view(self.store.control, f"posts:Telegram:{job}:fa", user_id=123)
        tg_cbs = [b.callback_data for row in tg_keys.inline_keyboard for b in row if b.callback_data]
        self.assertIn(f"post_more:Telegram:{job}:fa", tg_cbs)
        _, more_keys = callback_view(self.store.control, f"post_more:Telegram:{job}:fa", user_id=123)
        tg_copy = [b.copy_text.text for row in more_keys.inline_keyboard for b in row if getattr(b, "copy_text", None)]
        self.assertTrue(any("ابزار رایگان" in t for t in tg_copy))

        # Candidate card shows clickable source link, and Skip & Hide immediately removes it from Picks.
        _, cand_keys = callback_view(self.store.control, f"candidate:{low_id}", user_id=123)
        self.assertTrue(any(b.callback_data == f"candidate:skip:{low_id}" for row in cand_keys.inline_keyboard for b in row))
        picks_after, _ = callback_view(self.store.control, f"candidate:skip:{low_id}", user_id=123)
        self.assertNotIn("Low score tool", picks_after)

        # Quick idea intake accepts any HTTPS website + note without SSH staging.
        from scout.bot import menu_reply
        quick_body, quick_keys = menu_reply(self.store.control, 123, "quick_idea",
                                            "Free AI video site https://example.org/video-ai", "req1")
        self.assertIn("Free AI video site", quick_body)
        self.assertTrue(any(getattr(b, "url", None) == "https://example.org/video-ai"
                            for row in quick_keys.inline_keyboard for b in row))

        # Monid viral lead accepts non-GitHub website URL and can promote straight to Picks.
        from scout.monid_discovery import MonidDiscovery
        import time
        MonidDiscovery(self.db)
        with self.db:
            lead_id = self.db.execute(
                """INSERT INTO monid_discovery_items(platform,external_id,url,title,observed)
                   VALUES ('youtube','VID999','https://www.youtube.com/watch?v=VID999','Free AI video tool',?)""",
                (time.time(),),
            ).lastrowid
        menu_reply(self.store.control, 123, f"monid_project:{lead_id}", "https://example.org/tool", "req2")
        self.assertEqual(MonidDiscovery(self.db).get(lead_id)["project_url"], "https://example.org/tool")
        prom_body, _ = callback_view(self.store.control, f"monid_promote:{lead_id}", user_id=123)
        self.assertIn("Free AI video tool", prom_body)


class OfficialAnnouncementInvestigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_official_publisher_feed_fetches_verifies_delivers_and_reaches_post_desk(self):
        import importlib.util
        import time
        from dataclasses import asdict
        from pathlib import Path
        from unittest.mock import AsyncMock, patch
        from scout import post_desk
        from scout.feed_format import FeedEntry
        from scout.feed_store import FeedStore
        from scout.providers import Evaluation, Usage
        from scout.recommendations import Recommendations

        spec = importlib.util.spec_from_file_location(
            "scout_daily_feeds_test_mod", Path(__file__).resolve().parents[1] / "deploy" / "scout-daily-feeds.py"
        )
        daily = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(daily)

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with open_store(directory / "scout.sqlite3") as store:
                db = store.db
                feeds = FeedStore(db)
                feed_url = "https://ollama.com/blog/rss.xml"
                post_url = "https://ollama.com/blog/speech-models"
                claim = "Ollama now supports running local open speech models."
                drix_source = feeds.add(daily.DRIX)
                feeds.authorize(drix_source, "Fixture Drix.", ai=True)
                feeds.enable(drix_source, False)
                source = feeds.add(feed_url)
                feeds.authorize(source, "Official Ollama blog announcement feed.", ai=True)
                feeds.enable(source, True)
                feeds.backfill(source, 5)
                store.editorial.set_enabled(True)
                store.investigation.settings_update(enabled=1, auto=0)
                with db:
                    store.editorial.profiles.new_version(MISS_AI_PRIORITIES, MISS_AI_DEPRIORITIES, "manual_edit", 1)

                class DummyDrix:
                    def __init__(self, *args, **kwargs):
                        pass

                    async def poll(self):
                        return False

                config = {
                    "began": time.time(),
                    "source_id": drix_source,
                    "grant_id": 1,
                    "publishers": {feed_url: {"source_id": source, "grant_id": 1}},
                }
                run = daily.ScheduledReview(store, {"Run": DummyDrix}, config, directory, {}, {})

                async def feed_fetch(args, hosts, operation):
                    return {"entries": [asdict(FeedEntry("speech-1", post_url, "Speech models in Ollama", claim, time.time()))]}

                with patch.object(daily, "public_request", feed_fetch):
                    await run.collect()
                ids = run.authorized_sources()
                self.assertEqual(run.admit(ids), 1)
                editor = daily.ScopedEditorial(db, ids)
                batch = editor.claim_batch("fixture", 12, 0, flush=True)
                self.assertEqual(len(batch), 1)
                editor.finish_batch(
                    batch,
                    {batch[0].id: Evaluation(95, 92, 85, "workflow", "Run speech models locally.", ["Practical"], [claim], "investigate")},
                    {},
                    Usage(),
                    1,
                )

                seen_urls = []

                class Analyst:
                    name = "fixture"

                    async def research(self, schema, instructions, payload):
                        packet, = payload["evidence"]
                        seen_urls.append(packet["url"])
                        passage = next(part for part in packet["passages"] if part["text"] == claim)
                        return {
                            "findings": [{
                                "claim_id": "C1", "assessment": "supported", "reason": "Confirmed by official blog.",
                                "evidence_needed": "",
                                "citations": [{
                                    "evidence_id": packet["evidence_id"], "passage_id": passage["passage_id"],
                                    "relation": "support", "quality": "factual",
                                }],
                            }]
                        }, Usage(50, 10)

                transport = AsyncMock(return_value={"url": post_url, "title": "Speech models in Ollama", "text": claim})
                with patch.object(daily.OfferEvidence, "_public_request", transport):
                    self.assertTrue(await run.investigate(ids, Analyst(), set()))
                self.assertEqual(seen_urls, [post_url])
                job_id = store.investigation.editorial_job(batch[0].id)["id"]
                report = store.investigation.report(job_id)
                self.assertEqual(report["next_action"], "review")
                self.assertEqual(report["claims"][0]["status"], "supported")

                rec = Recommendations(db)
                rec.subscribe(7, True)

                async def bot_poll(_):
                    item = rec.claim({7})
                    self.assertEqual(item.job_id, job_id)
                    rec.finish(item.id, "sent")

                with patch.object(daily.asyncio, "sleep", bot_poll):
                    await run.deliver(ids, 7)

                post_desk.initialize(db)
                ready = post_desk.ready_reports(db, 7)
                self.assertEqual(len(ready), 1)
                self.assertEqual(ready[0][0]["id"], job_id)
                self.assertEqual(ready[0][1], post_url)
                self.assertEqual(len(post_desk.writing_batch(db, 7)), 1)

                # Admin team members can also see official_announcement Ready posts.
                from scout.bot_access import Team, owner_context
                team = Team(db)
                team.initialize()
                team.change(88, "admin", frozenset({7}))
                tok = owner_context.set(frozenset({7}))
                try:
                    admin_ready = post_desk.ready_reports(db, 88)
                    self.assertEqual([r[0]["id"] for r in admin_ready], [job_id])
                finally:
                    owner_context.reset(tok)

    def test_monid_traction_filter_official_url_auto_admit_and_clean_home(self):
        import time
        from datetime import UTC, datetime
        from scout import monid_discovery as m
        from scout.bot import callback_view

        now = time.time()
        iso = datetime.fromtimestamp(now - 60, UTC).isoformat()
        returned, rows = m.metadata("reddit", {"posts": [
            {"id": "low1", "url": "https://www.reddit.com/r/LocalLLaMA/comments/low1/x/",
             "title": "How do you use local AI?", "text": "Just asking", "likes": 3, "postedAt": iso},
            {"id": "q1", "url": "https://www.reddit.com/r/LocalLLaMA/comments/q1/x/",
             "title": "What is the best local model right now?", "text": "No links here", "likes": 120, "postedAt": iso},
            {"id": "good1", "url": "https://www.reddit.com/r/LocalLLaMA/comments/good1/x/",
             "title": "New open speech model released on Hugging Face",
             "text": "Official weights at https://huggingface.co/Zyphra/ZONOS3-Small", "likes": 240, "postedAt": iso},
        ]}, now)
        self.assertEqual(returned, 3)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "good1")
        self.assertEqual(rows[0][10], "https://huggingface.co/Zyphra/ZONOS3-Small")

        with tempfile.TemporaryDirectory() as tmp:
            with open_store(Path(tmp) / "scout.sqlite3") as store:
                store.editorial.set_enabled(True)
                with store.db:
                    store.editorial.profiles.new_version(MISS_AI_PRIORITIES, MISS_AI_DEPRIORITIES, "manual_edit", 1)
                monid = m.MonidDiscovery(store.db)
                with store.db:
                    store.db.executemany(
                        """INSERT INTO monid_discovery_items(platform,external_id,url,title,published,observed,
                           likes,comments,shares,views,project_url) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        rows,
                    )
                self.assertEqual(monid.admit_official_leads(store.editorial, 7, now=now), 1)
                self.assertEqual(monid.admit_official_leads(store.editorial, 7, now=now), 0)
                self.assertEqual(store.db.execute("SELECT count(*) FROM editorial_jobs").fetchone()[0], 1)

                # Home no longer shows Viral discovery; Sources holds it.
                _, home_kb = callback_view(store.control, "home", user_id=7)
                home_cbs = [b.callback_data for row in home_kb.inline_keyboard for b in row if b.callback_data]
                self.assertNotIn("trending", home_cbs)
                _, src_kb = callback_view(store.control, "social_sources", user_id=7)
                src_cbs = [b.callback_data for row in src_kb.inline_keyboard for b in row if b.callback_data]
                self.assertIn("trending", src_cbs)

    def test_telegram_native_entities_clean_footer_and_inline_buttons(self):
        from scout import channel_posts

        row = {
            "provenance": "authorized_feed",
            "attribution": json.dumps({
                "author": "Hugging Face",
                "canonical_url": "https://huggingface.co/blog/lfm3",
                "license": "official_announcement",
            }),
            "result": json.dumps({
                "telegram_fa": (
                    "⚡️ خبر فوری | سهمیه `۲ برابر` تا `اول ژانویه`\n\n"
                    "🔹 ریست ساعت `۰۳:۳۰ بامداد به وقت ایران`\n\n"
                    "> هدیه ویژه تعطیلات برای کاربران\n\n"
                    ">> جزئیات فنی بیشتر برای کاربران حرفه‌ای\n\n"
                    "پاسخ مخفی: ||کد تست||\n\n"
                    "#هوش_مصنوعی #ابزار_رایگان"
                )
            }, ensure_ascii=False),
        }
        rendered = channel_posts.draft(row, "https://huggingface.co/blog/lfm3", "telegram_fa")
        # No clunky "برگرفته از" or raw URL in official announcement body.
        self.assertNotIn("برگرفته از", rendered)
        self.assertNotIn("https://huggingface.co/blog/lfm3", rendered)
        self.assertTrue(rendered.endswith("\n\n↳ @TheMissAI"))
        types = [e.type for e in rendered.entities]
        self.assertIn("blockquote", types)
        self.assertIn("expandable_blockquote", types)
        self.assertIn("spoiler", types)
        self.assertIn("code", types)
        self.assertIn("text_link", types)
        # Inline buttons stay disabled on channel posts so Telegram comments stay enabled;
        # source links are embedded cleanly as hyperlinked text_link entities above ↳ @TheMissAI.
        self.assertIsNone(channel_posts.channel_buttons("https://huggingface.co/blog/lfm3", "fa", "خبر فوری"))
        linked = channel_posts.with_source_link(rendered, "https://huggingface.co/blog/lfm3", "fa")
        self.assertIn("🔗 لینک ابزار / منبع\n↳ @TheMissAI", linked)
        link_entities = [e for e in linked.entities if e.type == "text_link"]
        self.assertEqual([e.url for e in link_entities], ["https://huggingface.co/blog/lfm3", "https://t.me/TheMissAI"])
        # Verify UTF-16 slices of both text_link entities match exact visible labels!
        encoded = linked.encode("utf-16-le")
        for ent, expected_text in zip(link_entities, ("لینک ابزار / منبع", "@TheMissAI")):
            piece = encoded[ent.offset * 2 : (ent.offset + ent.length) * 2].decode("utf-16-le")
            self.assertEqual(piece, expected_text)

    async def test_channel_publish_with_photo_and_optional_source_button(self):
        import os
        import time
        from unittest.mock import AsyncMock, patch
        from scout import channel_posts, post_desk, post_images
        from scout.recommendations import Recommendations

        png = b"\x89PNG\r\n\x1a\nphoto-publish-fixture"
        with tempfile.TemporaryDirectory() as tmp:
            with open_store(Path(tmp) / "scout.sqlite3") as store:
                db = store.db
                post_desk.initialize(db)
                post_images.initialize(db)
                store.editorial.set_enabled(True)
                store.investigation.set_enabled(True)
                with db:
                    store.editorial.profiles.new_version(MISS_AI_PRIORITIES, MISS_AI_DEPRIORITIES, "manual_edit", 1)
                ed_id = editorial_result(store, "[Both] Photo publish test", 96)
                outbox = Recommendations(db)
                outbox.subscribe(123, True)
                job, _ = store.investigation.request_editorial(ed_id, None)
                work = store.investigation.take("mock")
                rep = report_for(work)
                rep["claims"] = rep["claims"][:1]
                rep["questions"] = []
                rep["next_action"] = "review"
                store.investigation.complete(work, rep, 4)
                outbox.finish(outbox.claim(frozenset({123})).id, "sent")
                with db:
                    db.execute(
                        "INSERT INTO bot_post_copies(job_id,requested_at,attempted_at,result) VALUES (?,1,1,?)",
                        (job, json.dumps({
                            "title": "تست انتشار با عکس", "summary": "خلاصه", "benefit": "فایده", "caveats": "نکته",
                            "claims": [{"text": "ادعا", "reason": "دلیل"}],
                            "fa": "تست", "en": "Test",
                            "telegram_fa": "⚡️ خبر فوری | تست انتشار با عکس\n\n🔹 نکته `۱`",
                            "telegram_en": "⚡️ Breaking | Photo test\n\n🔹 Spec `1`",
                        }, ensure_ascii=False)),
                    )
                fp, _ = post_images.context(db, 123, job)
                now = time.time()
                with db:
                    db.execute(
                        "INSERT INTO bot_post_images VALUES (?,123,?,1,'ready',?,?,?)",
                        (job, fp, now, now, png),
                    )
                bot = AsyncMock()
                bot.send_photo.return_value = type("Msg", (), {"message_id": 77})()
                with patch.dict(os.environ, {"SCOUT_PUBLIC_CHANNEL_ID": "-1001234567890"}):
                    _, _, text, tok = channel_posts.preview(db, 123, job, "fa")
                    url = await channel_posts.publish(
                        bot, db, 123, job, "fa", tok, text, with_image=True, include_source=False
                    )
                self.assertTrue(url.endswith("/77"))
                bot.send_photo.assert_awaited_once()
                bot.send_message.assert_not_awaited()
                kwargs = bot.send_photo.await_args.kwargs
                self.assertEqual(kwargs["caption"], text)
                self.assertNotIn("reply_markup", kwargs)
                # Publishing automatically records an approve decision in editorial memory.
                fb = db.execute("SELECT action, feedback FROM memory_feedback ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual((fb["action"], fb["feedback"]), ("approve", "Published to Telegram channel"))

    def test_persian_rtl_line_validation(self):
        from scout import post_desk, strategy

        self.assertLessEqual(len(strategy.DEFAULTS["x"]), 500)
        self.assertLessEqual(len(strategy.DEFAULTS["telegram"]), 500)

        # Lines starting with English/Latin break RTL in Telegram and X.
        self.assertFalse(post_desk.rtl_lines_ok("🤯 **H3 Max ویدیو رو سریع می‌سازه!**\n\nتوضیح فارسی"))
        self.assertFalse(post_desk.rtl_lines_ok("عنوان فارسی\n\n🔹 **Pro** تا `۵ کار` هم‌زمان"))
        self.assertFalse(post_desk.rtl_lines_ok("عنوان فارسی\n\n>> Liquid AI از مدل ۴ بیتی استفاده کرده"))
        self.assertFalse(post_desk.rtl_lines_ok("عنوان فارسی\n\n• Claude از ابزار کمک گرفت"))

        # Persian-leading lines and fenced English code blocks are valid.
        good = (
            "🤯 **مدل H3 Max ویدیو رو سریع می‌سازه!**\n\n"
            "شرکت Liquid AI سرعت رو تا `۴٫۵ برابر` برده.\n\n"
            "🔹 **پلن Pro** تا `۵ کار` هم‌زمان\n"
            ">> شرکت Liquid AI از موتور استنتاج خودش استفاده کرده.\n\n"
            "```bash\nollama run qwen3\n```\n\n"
            "#هوش_مصنوعی #H3Max"
        )
        self.assertTrue(post_desk.rtl_lines_ok(good))
        source = {"draft_allowed": True, "claims": [{"text": "a", "reason": "b"}]}
        sample = {
            "title": "عنوان", "summary": "خلاصه", "benefit": "فایده", "caveats": "نکته",
            "claims": [{"text": "ادعا", "reason": "دلیل"}],
            "fa": "سرعت مدل جدید عالیه ⚡\n• پلن Pro تا ۵ کار هم‌زمان",
            "en": "New model is fast\n• Pro plan gets 5 jobs",
            "telegram_fa": good,
            "telegram_en": "Fast model\n\nDetails here",
        }
        self.assertTrue(post_desk.validated(sample, source))
        bad = dict(sample, fa="سرعت مدل جدید عالیه ⚡\n• Pro تا ۵ کار هم‌زمان")
        self.assertFalse(post_desk.validated(bad, source))

    def test_freshness_gate_and_topic_dedup(self):
        import importlib.util
        import time
        from pathlib import Path
        from scout.feed_format import FeedEntry
        from scout.feed_store import FeedStore

        spec = importlib.util.spec_from_file_location(
            "scout_daily_feeds_dedup_mod", Path(__file__).resolve().parents[1] / "deploy" / "scout-daily-feeds.py"
        )
        daily = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(daily)

        with tempfile.TemporaryDirectory() as tmp:
            with open_store(Path(tmp) / "scout.sqlite3") as store:
                db = store.db
                feeds = FeedStore(db)
                feed_url = "https://ollama.com/blog/rss.xml"
                sid = feeds.add(feed_url)
                feeds.authorize(sid, "Official Ollama feed.", ai=True)
                feeds.enable(sid, True)
                scoped = daily.ScheduledFeeds(db, sid, feed_url, 1)
                source = db.execute("SELECT * FROM feed_sources WHERE id=?", (sid,)).fetchone()
                now = time.time()
                # 1. Stale 2025 post (>14 days old) is recorded but NOT eligible.
                stale = FeedEntry("old-1", "https://ollama.com/blog/old", "Qwen-Image 2025", "Old post", now - 40 * 86400)
                scoped._record(stale, source, True, now)
                # 2. Fresh launch post IS eligible.
                fresh = FeedEntry("new-1", "https://ollama.com/blog/h3-max", "Introducing H3 Max by fal", "Fresh", now - 3600)
                scoped._record(fresh, source, True, now)
                # 3. Duplicate post on same launch within 7 days is recorded but NOT eligible.
                dup = FeedEntry("new-2", "https://ollama.com/blog/h3-max-infra", "H3 Max: Built with fal Inference and Training", "Dup", now - 1800)
                scoped._record(dup, source, True, now)
                # 4. Distinct fresh news IS eligible.
                distinct = FeedEntry("new-3", "https://ollama.com/blog/codex-limits", "OpenAI resets Codex holiday limits", "Fresh", now - 900)
                scoped._record(distinct, source, True, now)

                eligible = [
                    r[0] for r in db.execute(
                        "SELECT entry_key FROM feed_occurrences WHERE eligible_grant IS NOT NULL ORDER BY id"
                    ).fetchall()
                ]
                self.assertEqual(eligible, ["new-1", "new-3"])

    async def test_social_official_url_discovery_excludes_raw_social_text(self):
        import time
        from pathlib import Path
        from scout.project_discovery import ProjectDiscovery, official_ai_url

        # URL filtering: keeps specific official AI tool/model URLs, strips UTM, skips GitHub/login/root.
        self.assertEqual(
            official_ai_url("https://huggingface.co/Zyphra/ZONOS3-Small?utm_source=x&ref=1"),
            "https://huggingface.co/Zyphra/ZONOS3-Small",
        )
        self.assertIsNone(official_ai_url("https://github.com/owner/repo"))
        self.assertIsNone(official_ai_url("https://huggingface.co/"))
        self.assertIsNone(official_ai_url("https://openai.com/login"))
        self.assertIsNone(official_ai_url("https://random-spam.example/free"))

        with tempfile.TemporaryDirectory() as tmp:
            with open_store(Path(tmp) / "scout.sqlite3") as store:
                db = store.db
                store.editorial.set_enabled(True)
                now = time.time()
                with db:
                    store.editorial.profiles.new_version(MISS_AI_PRIORITIES, MISS_AI_DEPRIORITIES, "manual_edit", 1)
                    db.execute(
                        "INSERT INTO x_provider_accounts(label,account_ref,plan,credits,external_buffer,backfill_reserve,retry_reserve,approved) "
                        "VALUES ('personal-free','acct-1','free',20,0,0,0,1)"
                    )
                    sid = db.execute("INSERT INTO x_sources(handle,interval_seconds,monitoring_requested,removed) VALUES ('openrouter',86400,1,0)").lastrowid
                    db.execute("INSERT INTO x_source_allocations(source_id,account) VALUES (?,'personal-free')", (sid,))
                    db.execute("INSERT INTO x_collection_state(source_id,retention_days,authorized,status) VALUES (?,30,1,'ready')", (sid,))
                    db.execute(
                        "INSERT INTO x_timeline_posts(source_id,post_id,posted_at,text,last_seen) VALUES (?,?,?,?,?)",
                        (sid, "12345", int(now - 600), "RAW_SECRET_TWEET_TEXT https://huggingface.co/Zyphra/ZONOS3-Small?utm_medium=x", now),
                    )
                projects = ProjectDiscovery(db, {}, telegram=[], x=["openrouter"])

                async def fake_fetch(url, hosts, operation):
                    self.assertEqual(operation, "document")
                    self.assertEqual(hosts, ["huggingface.co"])
                    return {
                        "url": url,
                        "title": "Zyphra/ZONOS3-Small · Hugging Face",
                        "text": "Open-weight 61B audio multimodal model supporting ASR, TTS, and voice cloning.",
                    }

                admitted = await projects.admit_official_links(store.editorial, 123, fetch=fake_fetch)
                self.assertEqual(admitted, 1)
                # Replay must be idempotent (0 new admissions).
                self.assertEqual(await projects.admit_official_links(store.editorial, 123, fetch=fake_fetch), 0)
                row = db.execute("SELECT name, text FROM editorial_inputs ORDER BY id DESC LIMIT 1").fetchone()
                self.assertIn("Zyphra/ZONOS3-Small", row["name"])
                # Raw X tweet text MUST NOT leak into AI editorial input!
                self.assertNotIn("RAW_SECRET_TWEET_TEXT", row["text"])
                self.assertIn("https://huggingface.co/Zyphra/ZONOS3-Small", row["text"])

                # Also verify t.co short-link expansion resolves into official/GitHub discovery cleanly!
                with db:
                    db.execute(
                        "INSERT INTO x_timeline_posts(source_id,post_id,posted_at,text,last_seen) VALUES (?,?,?,?,?)",
                        (sid, "12346", int(now - 300), "Check this https://t.co/AbCdEf1234", now),
                    )
                async def fake_tco(url, hosts, operation):
                    self.assertEqual(operation, "x_short_link")
                    self.assertEqual(hosts, ["t.co"])
                    return {"destination": "https://www.openhands.dev/freetokens"}
                self.assertEqual(await projects.expand_x_short_links(fetch=fake_tco), 1)
                self.assertEqual(await projects.expand_x_short_links(fetch=fake_tco), 0)
                urls = [u for _, u in projects.official_links()]
                self.assertIn("https://www.openhands.dev/freetokens", urls)

    def test_fixed_claims_prunes_unverified_trivia_when_core_official_claim_supported(self):
        from scout.intelligent_research import InvestigationRun, ResearchLimits
        from scout.research import Candidate, Claim, ResearchDocument, Source

        with tempfile.TemporaryDirectory() as tmp:
            with open_store(Path(tmp) / "scout.sqlite3") as store:
                url = "https://www.anthropic.com/claude-opus-5-6-and-sonnet-5-6"
                cand = Candidate(
                    name="[Both] Claude Opus 5.6 and Sonnet 5.6",
                    summary="Anthropic launched Opus 5.6 and Sonnet 5.6.",
                    claims=(
                        Claim("Anthropic launched Claude Opus 5.6 on December 21, 2026.", "features"),
                        Claim("Opus 5.6 keeps Opus 5.5 pricing at $4/$20 per million tokens.", "pricing"),
                    ),
                    sources=(Source(url, "official"),),
                )
                store.investigation.set_enabled(True)
                job_id, _ = store.investigation.request_fixture(cand)
                work = store.investigation.take("mock")

                class DummyProvider:
                    name = "official"
                    reviewed_sources = {}
                    def attribute(self, source):
                        return Source(source.url, "official")
                    def allows(self, u):
                        return u == url
                    def assess(self, source, claim):
                        return source, claim

                run = InvestigationRun(
                    store.investigation,
                    work,
                    DummyProvider(),
                    analyst=None,
                    search=None,
                    limits=ResearchLimits(rounds=1, searches=0, pages=1, ai_calls=1, tokens=10000, seconds=60),
                    fixed_claims=True,
                )
                run.documents[url] = (
                    Source(url, "official"),
                    ResearchDocument(
                        url,
                        "Introducing Claude Opus 5.6",
                        "Opus 5.6 is available at $4 per million input tokens and $20 per million output tokens.",
                        1.0,
                    ),
                )
                packets = run.packets()
                eid = packets[0]["evidence_id"]
                analysis = {
                    "findings": {
                        "C1": {
                            "resolved": False,
                            "reason": "No calendar date in body.",
                            "needed": "Dated release record.",
                            "observations": [{
                                "url": url, "kind": "official", "current": True, "quality": "factual",
                                "relation": "partial_support", "direct_claim_match": False,
                                "excerpt": "Introducing Claude Opus 5.6", "evidence_id": eid,
                            }],
                        },
                        "C2": {
                            "resolved": True,
                            "reason": "Explicitly confirmed in official announcement.",
                            "needed": "",
                            "observations": [{
                                "url": url, "kind": "official", "current": True, "quality": "factual",
                                "relation": "support", "direct_claim_match": True,
                                "excerpt": "Opus 5.6 is available at $4 per million input tokens and $20 per million output tokens.",
                                "evidence_id": eid,
                            }],
                        },
                    },
                    "questions": ["Confirm date?"],
                    "new_claims": [],
                    "practical_value": "Same price as Opus 5.5.",
                }
                report, unresolved = run.report(analysis, packets)
                self.assertFalse(unresolved)
                self.assertEqual(report["next_action"], "review")
                self.assertEqual(len(report["claims"]), 1)
                self.assertIn("$4/$20", report["claims"][0]["text"])
                self.assertEqual(report["questions"], [])
                self.assertIn("December 21, 2026", report["follow_up_claims"][0])


class NewsDeskAndXToTelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_news_section_filters_news_and_x2tg_publishes_photo_without_reply_markup(self):
        import os
        from unittest.mock import patch
        from scout import x_to_telegram

        with tempfile.TemporaryDirectory() as tmp:
            with open_store(Path(tmp) / "scout.sqlite3") as store:
                db = store.db
                post_desk.initialize(db)
                store.editorial.set_enabled(True)
                store.investigation.set_enabled(True)
                with db:
                    store.editorial.profiles.new_version(MISS_AI_PRIORITIES, MISS_AI_DEPRIORITIES, "manual_edit", 1)
                news_ed = editorial_result(store, "[Both] OpenAI launches GPT-5.4 Mini", 95)
                tool_ed = editorial_result(store, "[Both] Awesome Local PDF Parser", 92)
                outbox = Recommendations(db)
                outbox.subscribe(123, True)
                jobs = {}
                for label, ed_id, title_fa, tg_fa in (
                    ("news", news_ed, "خبر مهم OpenAI", "📰 خبر | مدل جدید OpenAI معرفی شد\n\n🔹 رایگان برای کاربران\n#هوش_مصنوعی"),
                    ("tool", tool_ed, "ابزار محلی PDF", "🔥 ابزار رایگان محلی PDF\n\n🔹 متن‌باز و رایگان\n#ابزار_رایگان"),
                ):
                    job, _ = store.investigation.request_editorial(ed_id, None)
                    work = store.investigation.take("mock")
                    rep = report_for(work)
                    rep["claims"] = rep["claims"][:1]
                    rep["questions"] = []
                    rep["next_action"] = "review"
                    store.investigation.complete(work, rep, 4)
                    outbox.finish(outbox.claim(frozenset({123})).id, "sent")
                    with db:
                        db.execute(
                            "INSERT INTO bot_post_copies(job_id,requested_at,attempted_at,result) VALUES (?,1,1,?)",
                            (job, json.dumps({
                                "title": title_fa, "summary": "خلاصه", "benefit": "فایده", "caveats": "",
                                "claims": [{"text": "ادعا", "reason": "دلیل"}],
                                "fa": title_fa, "en": label, "telegram_fa": tg_fa, "telegram_en": label,
                            }, ensure_ascii=False)),
                        )
                    jobs[label] = job

                with language_context(store.control, 123):
                    _, home_kb = callback_view(store.control, "home", user_id=123)
                    home_cbs = [b.callback_data for row in home_kb.inline_keyboard for b in row]
                    self.assertIn("ready:News", home_cbs)
                    self.assertIn("x2tg", home_cbs)

                    news_body, news_kb = callback_view(store.control, "ready:News", user_id=123)
                    news_cbs = [b.callback_data for row in news_kb.inline_keyboard for b in row]
                    self.assertTrue(any(cb == f"posts:News:{jobs['news']}:en" for cb in news_cbs))
                    self.assertFalse(any(f":{jobs['tool']}:" in cb for cb in news_cbs))

                    # Ready Telegram strictly excludes News posts (zero mixing between News and Telegram!).
                    _, tg_kb = callback_view(store.control, "ready:Telegram", user_id=123)
                    tg_cbs = [b.callback_data for row in tg_kb.inline_keyboard for b in row]
                    self.assertTrue(any(cb == f"posts:Telegram:{jobs['tool']}:en" for cb in tg_cbs))
                    self.assertFalse(any(f":{jobs['news']}:" in cb for cb in tg_cbs))

                    # News is routed to Telegram ONLY (never shown under ready:X), while viral free tools/offers go to Both.
                    _, x_kb = callback_view(store.control, "ready:X", user_id=123)
                    x_cbs = [b.callback_data for row in x_kb.inline_keyboard for b in row]
                    self.assertFalse(any(f":{jobs['news']}:" in cb for cb in x_cbs))
                    self.assertEqual(
                        post_desk.route_targets({"name": "[Both] Two free months of Replit Pro", "evaluation": json.dumps({"category": "affordable_access", "summary": "Free 2 months Replit Pro"})}),
                        ["X", "Telegram"],
                    )
                    self.assertEqual(
                        post_desk.route_targets({"name": "[Both] claude-code-router", "evaluation": json.dumps({"category": "open_source", "summary": "Local proxy router for Claude Code"})}),
                        ["Telegram"],
                    )
                    self.assertEqual(
                        post_desk.route_targets({"name": "[Both] OpenAI launches GPT-5.4", "evaluation": json.dumps({"category": "news", "summary": "OpenAI announcement"})}),
                        ["Telegram"],
                    )
                    self.assertEqual(
                        post_desk.route_targets({"name": "[Both] stickman-video-director", "evaluation": json.dumps({"category": "open_source", "summary": "Free local AI stickman video creator"})}),
                        ["X", "Telegram"],
                    )
                    self.assertEqual(
                        post_desk.route_targets({"name": "[Both] unity-mcp", "evaluation": json.dumps({"category": "workflow", "summary": "Unity scene MCP tool"})}),
                        ["Telegram"],
                    )
                    self.assertEqual(
                        post_desk.route_targets({"name": "[Both] nanobrowser", "evaluation": json.dumps({"category": "open_source", "summary": "Free AI browser automation"})}),
                        ["X", "Telegram"],
                    )
                    from scout.project_discovery import official_ai_url
                    self.assertEqual(official_ai_url("https://loremotion.com/"), "https://loremotion.com/")
                    self.assertIsNone(official_ai_url("https://huggingface.co/"))

                    # Once published on Telegram, a [Both] news post disappears from ready:News immediately.
                    news_input_id = db.execute("SELECT input_id FROM editorial_jobs WHERE id=?", (news_ed,)).fetchone()[0]
                    with db:
                        db.execute("CREATE TABLE IF NOT EXISTS channel_posts (input_id INTEGER PRIMARY KEY, message INTEGER)")
                        db.execute("INSERT INTO channel_posts(input_id, message) VALUES (?, 999)", (news_input_id,))
                    _, news_after_kb = callback_view(store.control, "ready:News", user_id=123)
                    news_after_cbs = [b.callback_data for row in news_after_kb.inline_keyboard for b in row]
                    self.assertFalse(any(f":{jobs['news']}:" in cb for cb in news_after_cbs))

                    # Archiving a Ready post automatically records not_interesting in memory_feedback;
                    # Save for later stays neutral; Restoring clears the automatic archive signal.
                    from scout import inbox
                    tool_input_id = db.execute("SELECT input_id FROM editorial_jobs WHERE id=?", (tool_ed,)).fetchone()[0]
                    inbox.move(db, 123, jobs["tool"], "saved")
                    self.assertIsNone(db.execute("SELECT action FROM memory_feedback WHERE subject=?", (f"input:{tool_input_id}",)).fetchone())
                    inbox.move(db, 123, jobs["tool"], "archived")
                    fb = db.execute("SELECT action, feedback FROM memory_feedback WHERE subject=? ORDER BY id DESC LIMIT 1", (f"input:{tool_input_id}",)).fetchone()
                    self.assertEqual((fb["action"], fb["feedback"]), ("not_interesting", inbox.ARCHIVE_FEEDBACK))
                    inbox.move(db, 123, jobs["tool"], "active")
                    self.assertIsNone(db.execute("SELECT action FROM memory_feedback WHERE subject=?", (f"input:{tool_input_id}",)).fetchone())

                # X -> Telegram expansion + draft save + photo publish without reply_markup
                class DummyCodex:
                    async def research(self, schema, instructions, payload):
                        return {
                            "telegram_fa": "🔥 ابزار رایگان تولید ویدیو معرفی شد\n\n🔹 بدون نیاز به کارت بانکی\n🔹 خروجی باکیفیت و سریع\n\nشما تستش کردید؟\n\n#هوش_مصنوعی #ابزار_رایگان"
                        }, Usage()

                expanded = await x_to_telegram.expand_with_codex(
                    db,
                    "ابزار رایگان ویدیو بدون کارت بانکی https://example.org/video-ai",
                    "https://example.org/video-ai",
                    provider=DummyCodex(),
                    media_kind="photo",
                )
                self.assertTrue(post_desk.rtl_lines_ok(expanded))
                draft_id = x_to_telegram.save_draft(
                    db, 123,
                    x_text="ابزار رایگان ویدیو",
                    telegram_fa=expanded,
                    source_url="https://example.org/video-ai",
                    media_kind="photo",
                    media_file_id="AgACAgFixturePhoto",
                )
                _, x2tg_kb = callback_view(store.control, "x2tg", user_id=123)
                self.assertIn(f"x2tg_view:{draft_id}", [b.callback_data for row in x2tg_kb.inline_keyboard for b in row])

                sent_calls = []

                class DummyMsg:
                    message_id = 555

                class DummyBot:
                    async def send_photo(self, chat_id, photo, **kwargs):
                        sent_calls.append((chat_id, photo, kwargs))
                        return DummyMsg()

                with patch.dict(os.environ, {"SCOUT_PUBLIC_CHANNEL_ID": "-1003508934406"}):
                    url = await x_to_telegram.publish_draft(DummyBot(), db, 123, draft_id, include_source=True)
                self.assertEqual(url, "https://t.me/c/3508934406/555")
                self.assertEqual(len(sent_calls), 1)
                chat_id, photo_id, kwargs = sent_calls[0]
                self.assertEqual(chat_id, -1003508934406)
                self.assertEqual(photo_id, "AgACAgFixturePhoto")
                self.assertNotIn("reply_markup", kwargs)
                self.assertIn("🔗 لینک ابزار / منبع", kwargs["caption"])
                self.assertIn("↳ @TheMissAI", kwargs["caption"])
                self.assertTrue(any(e.type == "text_link" and e.url == "https://example.org/video-ai" for e in kwargs["caption_entities"]))

                # Verify fxtwitter video extraction + fallback to lower bitrate when top variant fails
                fx_sample = {
                    "text": "ابزار جدید ویدیو https://loremotion.com/",
                    "media": {
                        "all": [{
                            "type": "video",
                            "url": "https://video.twimg.com/amplify_video/1/vid/896x512/hi.mp4",
                            "variants": [
                                {"url": "https://video.twimg.com/amplify_video/1/pl/a.m3u8", "bitrate": 0, "content_type": "application/x-mpegURL"},
                                {"url": "https://video.twimg.com/amplify_video/1/vid/630x360/mid.mp4", "bitrate": 832000, "content_type": "video/mp4"},
                                {"url": "https://video.twimg.com/amplify_video/1/vid/896x512/hi.mp4", "bitrate": 2176000, "content_type": "video/mp4"},
                            ],
                        }]
                    },
                }
                fetched = await x_to_telegram.fetch_x_post(
                    "https://x.com/The_MissAI/status/2137475683496378827",
                    fx_fetcher=lambda pid: fx_sample,
                    downloader=lambda url: b"MP4DATA" if "mid.mp4" in url else None,
                )
                self.assertEqual(fetched["media_kind"], "video")
                self.assertEqual(fetched["media_bytes"], b"MP4DATA")
                self.assertEqual(fetched["source_url"], "https://loremotion.com/")

                # Multi-link & query-string referral links (like ?aff=...) are preserved cleanly.
                multi = x_to_telegram._extract_source_url("تست https://sub.omniai.cc/register?aff=f05731fe9b14 و https://github.com/org/repo")
                self.assertEqual(multi, "https://sub.omniai.cc/register?aff=f05731fe9b14\nhttps://github.com/org/repo")
                from scout import channel_posts
                rendered = channel_posts.with_source_link(x_to_telegram.render_telegram(expanded), multi, "fa")
                self.assertIn("🔗 لینک ۱ (sub.omniai.cc)", rendered)
                self.assertIn("🔗 لینک ۲ (github.com)", rendered)
                urls_in_ent = [e.url for e in rendered.entities if e.type == "text_link"]
                self.assertIn("https://sub.omniai.cc/register?aff=f05731fe9b14", urls_in_ent)
                self.assertIn("https://github.com/org/repo", urls_in_ent)

                # Verify Codex revision + cover image generation replacing X media
                class DummyReviseAndImageCodex:
                    async def research(self, schema, instructions, payload):
                        self.last_payload = payload
                        return {
                            "telegram_fa": "🔥 ابزار کاملاً رایگان تولید ویدیو بدون کارت بانکی\n\n🔹 نسخه کوتاه‌تر و مستقیم‌تر\n\nشما امتحانش کردید؟\n\n#هوش_مصنوعی #ابزار_رایگان"
                        }, Usage()

                    async def generate_image(self, prompt, max_bytes=None, reference_image=None):
                        self.last_prompt = prompt
                        self.last_ref = reference_image
                        return b"\x89PNG\r\n\x1a\nFAKEPNG", Usage()

                dummy = DummyReviseAndImageCodex()
                revised = await x_to_telegram.revise_with_codex(
                    db, "ابزار رایگان ویدیو", expanded, "کوتاه‌ترش کن و بگو بدون کارت بانکیه",
                    "https://example.org/video-ai", provider=dummy, media_kind="photo",
                )
                self.assertIn("بدون کارت بانکی", revised)
                self.assertIn("کوتاه‌ترش کن", dummy.last_payload["operator_request"])

                img_bytes, ext = await x_to_telegram.generate_cover_image(
                    db, "LoreMotion free AI video", revised, "https://loremotion.com/", provider=dummy,
                    reference_image=(b"\x89PNG\r\n\x1a\nLOGO", "png"),
                    extra_note="Put the LoreMotion logo cleanly in the center",
                )
                self.assertEqual(ext, "png")
                self.assertTrue(img_bytes.startswith(b"\x89PNG"))
                self.assertIn("LoreMotion", dummy.last_prompt)
                self.assertIn("Put the LoreMotion logo", dummy.last_prompt)
                self.assertEqual(dummy.last_ref, (b"\x89PNG\r\n\x1a\nLOGO", "png"))
                self.assertIn("MISS AI", dummy.last_prompt)

                # Replacing media on an existing draft swaps file_id for generated image bytes cleanly
                x_to_telegram.update_draft_media(db, 123, draft_id, media_kind="photo", media_file_id=None, media_bytes=img_bytes, media_ext=ext)
                replaced = x_to_telegram.get_draft(db, 123, draft_id)
                self.assertIsNone(replaced["media_file_id"])
                self.assertEqual(replaced["media_bytes"], img_bytes)
                self.assertEqual(replaced["media_ext"], "png")

                # Verify instant Codex revision on a Ready post (draft_requests.run_now)
                from scout import draft_requests
                tool_copy = post_desk.get_copy(db, jobs["tool"])
                fp = draft_requests.fingerprint(tool_copy, "telegram_fa")
                req_id = draft_requests.submit(db, 123, f"edit:{jobs['tool']}:telegram_fa:{fp}", "حجم و نیاز سخت‌افزاریش رو اضافه کن")

                class DummyInstantRevise:
                    async def research(self, schema, instructions, payload):
                        return {f"request_{req_id}": {"response": "🔥 ابزار رایگان محلی PDF\n\n🔹 حجم سبک و قابل اجرا روی لپ‌تاپ معمولی\n#ابزار_رایگان"}}, Usage()

                ok = await draft_requests.run_now(db, 123, req_id, provider=DummyInstantRevise())
                self.assertTrue(ok)
                req_row = draft_requests.request_for(db, 123, req_id)
                self.assertEqual(req_row["state"], "proposal")
                self.assertIn("لپ‌تاپ معمولی", req_row["result"])

    async def test_phase1_and_phase2_upgrades(self):
        import os
        import time
        from datetime import UTC, datetime, timedelta
        from unittest.mock import patch
        from scout import channel_posts, post_desk, post_images, scheduled_posts, x_to_telegram
        from scout.bot_access import owner_context
        from scout.providers import Evaluation, Usage
        from scout.recommendations import Recommendations
        from scout.store import Channel, Post

        with tempfile.TemporaryDirectory() as tmp:
            with open_store(Path(tmp) / "scout.sqlite3") as store:
                db = store.db
                post_desk.initialize(db)
                post_images.initialize(db)
                x_to_telegram.initialize(db)
                scheduled_posts.initialize(db)
                store.editorial.set_enabled(True)
                store.editorial.update_rule("priorities", "Useful AI tools and launches.")
                store.investigation.set_enabled(True)
                now = datetime.now(UTC)

                # 1. Unlock authorized_telegram into post_desk.ready_reports (active grant) + dedupe same URL
                ch = Channel(9001, "Approved AI Channel", "approved_ai")
                store.select_source(ch, 0)
                store.telegram_intake.authorize(ch.id, "Author grant", now - timedelta(days=2), now + timedelta(days=5), now + timedelta(days=6))
                store.save_posts([
                    Post(ch.id, 1, now + timedelta(seconds=10), "LocalMaxxer open-source local AI", "https://t.me/approved_ai/1", ("https://github.com/LocalMaxxer/LocalMaxxer",), None),
                    Post(ch.id, 2, now + timedelta(seconds=12), "LocalMaxxer duplicate post", "https://t.me/approved_ai/2", ("https://github.com/LocalMaxxer/LocalMaxxer",), None),
                ], managed_channel=ch.id, notify=False)
                self.assertEqual(store.telegram_intake.admit(store.editorial), 2)
                work_items = store.editorial.claim_batch("mock", 10, 0, flush=True)
                self.assertEqual(len(work_items), 2)
                ev_obj = Evaluation(
                    92, 90, 88, "news", "LocalMaxxer launch.", ["Great"], ["Open source"], "investigate",
                )
                store.editorial.finish_batch(work_items, {w.id: ev_obj for w in work_items}, {}, Usage(), 10)
                e_jobs = [w.id for w in work_items]
                outbox = Recommendations(db)
                outbox.subscribe(123, True)
                inv_ids = []
                for eid in e_jobs:
                    jid, _ = store.investigation.request_editorial(eid, f"k:{eid}")
                    inv_ids.append(jid)
                    work = store.investigation.take("mock")
                    url = "https://openai.com/news/localmaxxer-launch"
                    rep = {
                        "next_action": "review",
                        "summary": "LocalMaxxer announcement.",
                        "practical_value": "Free local tool.",
                        "limitations": [],
                        "questions": [],
                        "incomplete": False,
                        "claims": [{
                            "text": "LocalMaxxer launched.",
                            "status": "supported",
                            "reason": "Confirmed on OpenAI News.",
                            "evidence": [{"url": url, "kind": "official", "quote": "LocalMaxxer is an open source tool.", "relation": "support", "current": True, "approved_match_rule": True, "checked_at": now.isoformat()}],
                        }],
                    }
                    store.investigation.complete(work, rep, 10)
                    rec = outbox.claim({123})
                    if rec:
                        outbox.finish(rec.id, "sent")

                # Both owner 123 and second owner 456 see the authorized_telegram post, deduplicated from 2 -> 1!
                tok = owner_context.set(frozenset({123, 456}))
                try:
                    ready_for_owner2 = post_desk.ready_reports(db, 456)
                    self.assertEqual(len(ready_for_owner2), 1)
                    kept_job = ready_for_owner2[0][0]["id"]

                    copy_payload = {
                        "title": "خبر تازه LocalMaxxer",
                        "summary": "خلاصه خبر.",
                        "benefit": "کاربرد عملی.",
                        "caveats": "نیاز به تست.",
                        "claims": [{"text": "متن‌باز است.", "reason": "تأیید رسمی."}],
                        "fa": "🔥 ابزار رایگان LocalMaxxer منتشر شد",
                        "en": "🔥 Free LocalMaxxer just launched",
                        "telegram_fa": "📰 خبر | ابزار متن‌باز و رایگان LocalMaxxer منتشر شد\n\n🔹 اجرای کامل روی سیستم شخصی بدون هزینه\n\n#هوش_مصنوعی #ابزار_رایگان",
                        "telegram_en": "📰 News | Free open-source LocalMaxxer launched\n\n🔹 Runs locally for free\n\n#AI",
                    }
                    with db:
                        db.execute(
                            "INSERT INTO bot_post_copies(job_id,requested_at,result,attempted_at) VALUES (?,?,?,?)",
                            (kept_job, time.time(), json.dumps(copy_payload, ensure_ascii=False), time.time()),
                        )

                    # 2. Breaking news alert claims once (daytime Tehran) and does not repeat; GitHub repos are NOT news.
                    daytime_ts = datetime(2026, 12, 30, 8, 30, tzinfo=UTC).timestamp()  # 12:00 Tehran
                    with db:
                        db.execute("UPDATE bot_post_copies SET attempted_at=? WHERE job_id=?", (daytime_ts, kept_job))
                    alert1 = scheduled_posts.claim_news_alert(db, frozenset({123, 456}), now=daytime_ts)
                    self.assertIsNotNone(alert1)
                    self.assertEqual(alert1["job_id"], kept_job)
                    self.assertEqual(alert1["kind"], "news")
                    self.assertIsNone(scheduled_posts.claim_news_alert(db, frozenset({123, 456}), now=daytime_ts))
                    # GitHub/HF repo drops are NOT classified as breaking News even if category=='news'
                    fake_repo_row = {
                        "name": "[Both] YiMu-v1", "provenance": "independent_fixture", "attribution": None,
                        "evaluation": json.dumps({"category": "news"}),
                        "report": json.dumps({"claims": [{"evidence": [{"url": "https://huggingface.co/YiMu-VidGen/YiMu-v1"}]}]}),
                        "result": None,
                    }
                    self.assertFalse(post_desk.is_news(fake_repo_row))
                    # Cross-source dedup collapses independent_fixture HF + authorized_telegram GitHub on same model
                    dup_items = [
                        ({"id": 190, "input_id": 1385, "name": "[Telegram] YiMu v1 avatar", "provenance": "authorized_telegram", "result": "{}"}, "https://github.com/yimu-vidgen/yimu"),
                        ({"id": 188, "input_id": 1382, "name": "[Both] YiMu-VidGen/YiMu-v1 · Hugging Face", "provenance": "independent_fixture", "result": "{}"}, "https://huggingface.co/YiMu-VidGen/YiMu-v1"),
                    ]
                    self.assertEqual(len(post_desk.dedupe_ready(dup_items)), 1)
                    # Publishing one copy suppresses the duplicate input_id cleanly
                    kept_after_pub = post_desk.dedupe_ready(dup_items, published_inputs=frozenset({1382}))
                    self.assertEqual([r["input_id"] for r, _ in kept_after_pub], [1382])

                    # 3. Ready-post cover image with reference logo
                    class DummyRefCodex:
                        async def generate_image(self, prompt, max_bytes=None, reference_image=None):
                            self.ref = reference_image
                            self.prompt = prompt
                            return b"\x89PNG\r\n\x1a\nREADYCOVER", Usage()

                    ref_provider = DummyRefCodex()
                    img, ext = await post_images.generate_with_reference(
                        db, 456, kept_job, b"\x89PNG\r\n\x1a\nLOGO", "png", "Keep logo minimal", provider=ref_provider,
                    )
                    self.assertEqual(ext, "png")
                    self.assertEqual(ref_provider.ref, (b"\x89PNG\r\n\x1a\nLOGO", "png"))
                    self.assertIn("Keep logo minimal", ref_provider.prompt)
                    self.assertEqual(post_images.view(db, 456, kept_job)[0], "ready")

                    # 4. Schedule Ready post (with image) + publish_one publishes with zero reply_markup & prunes image bytes
                    sent_photos = []
                    class DummyMsg:
                        message_id = 777
                    class DummyBot:
                        async def send_photo(self, chat_id, photo, **kwargs):
                            sent_photos.append((chat_id, kwargs))
                            return DummyMsg()
                        async def send_message(self, chat_id, text, **kwargs):
                            return DummyMsg()

                    with patch.dict(os.environ, {"SCOUT_PUBLIC_CHANNEL_ID": "-1003508934406"}):
                        sched_id = scheduled_posts.schedule_ready(
                            db, 456, kept_job, "fa", with_image=True, include_source=True, publish_at=time.time() - 5,
                        )
                        self.assertEqual(scheduled_posts.count_scheduled(db), 1)
                        outcome = await scheduled_posts.publish_one(DummyBot(), db, frozenset({123, 456}))
                        self.assertIsNotNone(outcome)
                        owner_out, ok_out, url_out, _ = outcome
                        self.assertTrue(ok_out)
                        self.assertEqual(owner_out, 456)
                        self.assertEqual(url_out, "https://t.me/c/3508934406/777")
                        self.assertEqual(len(sent_photos), 1)
                        self.assertNotIn("reply_markup", sent_photos[0][1])

                    # 5. post_images.prune clears image bytes for already-published channel posts!
                    with db:
                        post_images.prune(db, time.time())
                    img_row = db.execute("SELECT state, image FROM bot_post_images WHERE job=?", (kept_job,)).fetchone()
                    self.assertEqual(img_row["state"], "expired")
                    self.assertIsNone(img_row["image"])

                    # 6. x_to_telegram.publish_draft clears media_bytes after publishing!
                    did = x_to_telegram.save_draft(
                        db, 456, x_text="Free AI tool",
                        telegram_fa="🔥 ابزار رایگان هوش مصنوعی\n\n🔹 تست خودکار\n\n#هوش_مصنوعی",
                        media_kind="photo", media_bytes=b"\xff\xd8\xffFAKEJPG", media_ext="jpg",
                    )
                    with patch.dict(os.environ, {"SCOUT_PUBLIC_CHANNEL_ID": "-1003508934406"}):
                        await x_to_telegram.publish_draft(DummyBot(), db, 456, did, include_source=False)
                    after_x2tg = db.execute("SELECT state, media_bytes FROM x_to_telegram_drafts WHERE id=?", (did,)).fetchone()
                    self.assertEqual(after_x2tg["state"], "published")
                    self.assertIsNone(after_x2tg["media_bytes"])

                    # 7. Quick-submitted operator idea shows Tehran ETA + Refresh + instant Telegram draft button,
                    #    and fires an automatic operator idea alert once reviewed.
                    from scout.bot import submit_quick_idea
                    q_body, q_kb = submit_quick_idea(
                        store.control, 456, "🤯 تست سرویس رایگان https://sub.omniai.cc/",
                    )
                    q_cbs = [b.callback_data for row in q_kb.inline_keyboard for b in row if b.callback_data]
                    self.assertIn("Queued for automatic review", q_body)
                    self.assertIn("Tehran", q_body)
                    self.assertTrue(any(cb.startswith("quick_draft_tg:") for cb in q_cbs))
                    self.assertTrue(any(cb.startswith("candidate:") for cb in q_cbs))
                    # Finish editorial triage as discard -> operator gets notified with quick_draft_tg fallback
                    pending = store.editorial.claim_batch("mock", 5, 0, flush=True)
                    self.assertTrue(pending)
                    disc_ev = Evaluation(40, 40, 40, "other", "Needs verification.", ["Unverified"], [], "discard")
                    store.editorial.finish_batch(pending, {w.id: disc_ev for w in pending}, {}, Usage(), 10)
                    idea_alert = scheduled_posts.claim_operator_idea_alert(db, frozenset({123, 456}))
                    self.assertIsNotNone(idea_alert)
                    self.assertEqual(idea_alert["stage"], "discarded")
                    self.assertEqual(idea_alert["owner"], 456)
                    self.assertIsNone(scheduled_posts.claim_operator_idea_alert(db, frozenset({123, 456})))
                    # Auto-discovered candidate_drafts (NOT submitted via submit_quick_idea) NEVER alert!
                    auto_did = store.editorial.stage_candidate({"name": "[Both] Auto Link", "summary": "Auto discovered", "sources": []})
                    auto_eid, _ = store.editorial.submit_candidate(auto_did, 123)
                    auto_work = store.editorial.claim_batch("mock", 5, 0, flush=True)
                    store.editorial.finish_batch(auto_work, {w.id: disc_ev for w in auto_work}, {}, Usage(), 10)
                    self.assertIsNone(scheduled_posts.claim_operator_idea_alert(db, frozenset({123, 456})))
                    # News alerts mute toggle works cleanly
                    scheduled_posts.set_news_alerts(db, False)
                    self.assertFalse(scheduled_posts.news_alerts_enabled(db))
                    self.assertIsNone(scheduled_posts.claim_news_alert(db, frozenset({123, 456})))

                    # 8. Buffer-style auto-spaced slots, Today's Channel Plan, reorder, bump, checklist, daily digest
                    parsed = scheduled_posts.parse_slots_text("۱۱:۳۰، ۱۵:۳۰ 19:00 22:00")
                    self.assertEqual(parsed, ["11:30", "15:30", "19:00", "22:00"])
                    scheduled_posts.set_slots(db, parsed)
                    # Anchor on a clean future day at 10:00 Tehran (06:30 UTC) so wall-clock publishes don't collide
                    t10_tehran = datetime(2027, 1, 2, 6, 30, tzinfo=UTC).timestamp()
                    s1_ts, s1_lbl = scheduled_posts.next_free_slot(db, now=t10_tehran)
                    self.assertIn("11:30", s1_lbl)
                    d1 = x_to_telegram.save_draft(db, 456, x_text="Tool Alpha free", telegram_fa="🔥 ابزار رایگان آلفا\n\n🔹 تست", source_url="https://alpha.example.org/")
                    d2 = x_to_telegram.save_draft(db, 456, x_text="Tool Beta free", telegram_fa="🔥 ابزار رایگان بتا\n\n🔹 تست")
                    sc1 = scheduled_posts.schedule_x2tg(db, 456, d1, include_source=True, publish_at=s1_ts)
                    # Next free slot MUST skip 11:30 and land on 15:30!
                    s2_ts, s2_lbl = scheduled_posts.next_free_slot(db, now=t10_tehran)
                    self.assertIn("15:30", s2_lbl)
                    sc2 = scheduled_posts.schedule_x2tg(db, 456, d2, include_source=False, publish_at=s2_ts)
                    plan = scheduled_posts.today_plan(db, now=t10_tehran)
                    self.assertEqual(plan["scheduled_count"], 2)
                    self.assertEqual(plan["empty_today"], 2)
                    self.assertEqual([s["status"] for s in plan["slots"]], ["scheduled", "scheduled", "empty", "empty"])
                    # Swap order swaps timestamps cleanly
                    self.assertTrue(scheduled_posts.swap_order(db, sc2, "up"))
                    t_sc2 = db.execute("SELECT publish_at FROM scheduled_channel_posts WHERE id=?", (sc2,)).fetchone()[0]
                    self.assertEqual(t_sc2, s1_ts)
                    # Bump moves item forward to 19:00
                    bumped_ts, bumped_lbl = scheduled_posts.bump_to_next_slot(db, sc1, now=t10_tehran)
                    self.assertIn("19:00", bumped_lbl)
                    self.assertGreater(bumped_ts, s2_ts)
                    # Quality checklist detects missing link on d2 vs present link on d1
                    chk1 = scheduled_posts.quality_check(db, 456, "x2tg", d1, include_source=True, now=t10_tehran)
                    chk2 = scheduled_posts.quality_check(db, 456, "x2tg", d2, include_source=True, now=t10_tehran)
                    self.assertTrue(chk1["has_link"])
                    self.assertFalse(chk2["has_link"])
                    self.assertIn("Tool link: Yes", scheduled_posts.format_checklist(chk1))
                    self.assertIn("No tool link", scheduled_posts.format_checklist(chk2))
                    # Daily digest fires once at 10:00 Tehran and not again the same day
                    dig = scheduled_posts.claim_daily_digest(db, frozenset({123, 456}), now=t10_tehran)
                    self.assertIsNotNone(dig)
                    self.assertEqual(dig["scheduled"], 2)
                    self.assertIsNone(scheduled_posts.claim_daily_digest(db, frozenset({123, 456}), now=t10_tehran))
                finally:
                    owner_context.reset(tok)
