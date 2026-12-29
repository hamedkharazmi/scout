import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from scout.bot import make_dispatcher
from scout.bot_access import Team, permitted
from scout.recommendations import Recommendations
from scout.store import Channel, open_store
from scout.feed_store import FeedStore
from scout.x_sources import XSources
from scout import inbox, post_desk
from test_operations import editorial_result, report_for


class TeamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        self.store = self.enterContext(open_store(self.root / "fixture.sqlite3"))
        self.control = self.store.control
        self.team = Team(self.store.db)
        self.team.initialize()
        self.owners = frozenset({123})
        self.bot = Bot("1000:synthetic")
        self.transport = AsyncMock(return_value=True)
        self.dp = make_dispatcher(self.control, 1000, self.owners)

    async def asyncTearDown(self):
        await self.bot.session.close()

    async def send(self, user, text=None, callback=None):
        message = Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=user, type="private"),
                          from_user=User(id=1000 if callback else user, is_bot=bool(callback), first_name="Fixture"),
                          text=text or "Menu")
        event = Update(update_id=1, message=message) if not callback else Update(
            update_id=1, callback_query=CallbackQuery(id="fixture", from_user=User(id=user, is_bot=False, first_name="Fixture"),
                                                       chat_instance="fixture", message=message, data=callback))
        self.transport.reset_mock()
        with patch.object(Bot, "__call__", self.transport):
            await self.dp.feed_update(self.bot, event)
        return [call.args[0] for call in self.transport.await_args_list]

    async def test_team_owner_only_and_revocation(self):
        self.assertEqual(await self.send(456, "/menu"), [])
        self.assertEqual((await self.send(456, "/my_id"))[0].text, "456")
        await self.send(123, "/team_add 456 admin")
        self.assertEqual(self.team.role(456, self.owners), "admin")
        await self.send(456, "/team_add 789 admin")
        self.assertIsNone(self.team.role(789, self.owners))
        await self.send(456, callback="setting:pause")
        self.assertTrue(self.control.settings().paused)
        await self.send(456, callback="setting:resume")
        self.assertFalse(self.control.settings().paused)
        await self.send(456, callback="team:789:admin")
        self.assertIsNone(self.team.role(789, self.owners))
        await self.send(123, callback="team:456:editor")
        self.assertEqual(self.team.role(456, self.owners), "editor")
        self.assertFalse(permitted("editor", "investigation:decision:1:approve"))
        self.assertTrue(permitted("admin", "investigation:decision:1:approve"))
        self.assertTrue(permitted("admin", "x_publish:1:1"))
        self.assertFalse(permitted("editor", "x_publish:1:1"))
        await self.send(456, callback="candidate:99999999999999999999")
        self.assertFalse(self.team.eligible("report", 2**63))
        self.assertTrue(await self.send(456, "/menu"))
        await self.send(123, callback="team:456:remove")
        self.assertEqual(await self.send(456, "/menu"), [])
        await self.send(123, callback="team:456:admin")
        self.assertIsNone(self.team.role(456, self.owners))
        with self.assertRaises(ValueError):
            self.team.change(123, "remove", self.owners)

    async def test_admin_dashboard_commands_and_owner_only_controls(self):
        self.team.change(456, "admin", self.owners)
        self.control.set_language(456, "fa")
        self.store.select_source(Channel(321, "Private fixture", None), 0)
        feed = FeedStore(self.store.db).add("https://example.org/private-feed-fixture")
        account = XSources(self.store.db).add("fixture")
        response = await self.send(456, "/start")
        menu = response[0].reply_markup.inline_keyboard
        actions = {button.callback_data: button.text for row in menu for button in row}
        self.assertEqual(actions["social_sources"], "منابع")
        settings_resp = await self.send(456, callback="settings")
        settings_actions = {button.callback_data: button.text for row in settings_resp[0].reply_markup.inline_keyboard for button in row}
        self.assertEqual(settings_actions["statistics"], "📊 آمار")
        self.assertEqual(settings_actions["inbox"], "📥 صندوق ورودی")
        for command in ("/stats", "/sources", "/inbox"):
            self.assertTrue((await self.send(456, command))[0].reply_markup.inline_keyboard)
        for action in ("stats_week", "stats_sources", "stats_queues", "stats_projects:0",
                       "stats_xquota", "daily_limits", "workers", "health", "daily:today",
                       "source:321", f"feed:{feed}", f"x_source:{account}",
                       "source_stats:tg:321", f"source_stats:web:{feed}",
                       f"source_stats:x:{account}", "box:review:0", "box:saved:0"):
            response = await self.send(456, callback=action)
            self.assertTrue(response[0].reply_markup, action)
            self.assertNotIn("Private fixture", response[0].text)
            self.assertNotIn("private-feed-fixture", response[0].text)
        for action in ("team", "team_new:789:admin", "input:team_member",
                       "previewtg:1:fa", "sendtg:1:fa:fixture", "x_publish:1:1"):
            response = await self.send(456, callback=action)
            self.assertTrue(response[0].show_alert, action)
        for action in ("strategy", "limit:codex", "box:requests:0", "posts"):
            self.assertTrue((await self.send(456, callback=action))[0].reply_markup, action)
        await self.send(456, "/limits codex 8")
        from scout.operations import Operations
        self.assertEqual(Operations(self.store.db).settings()["codex_calls"], 8)
        await self.send(456, callback="act:321:disable")
        self.assertFalse(self.control.source(321).enabled)
        self.assertIsNone(self.team.role(789, self.owners))
        self.assertFalse(FeedStore(self.store.db).source(feed)["enabled"])
        await self.send(456, callback=f"x_act:{account}:enable")
        self.assertTrue(XSources(self.store.db).inspect(account)["monitoring_requested"])

    async def test_admin_discovery_backlog_and_source_privacy(self):
        from scout.project_discovery import ProjectDiscovery,ProjectBacklog
        import time
        self.team.change(456,"admin",self.owners)
        self.store.select_source(Channel(321,"Private fixture",None),0)
        projects = ProjectDiscovery(self.store.db,{},telegram=(),x=())
        projects._remember([("web","https://github.com/fixture/old-ai-tool")])
        with self.store.db:
            self.store.db.execute("UPDATE social_project_leads SET last_seen=?", (time.time()-172800,))
        response = await self.send(456, callback="settings")
        self.assertIn("project_backlog:pending:0",{b.callback_data for row in response[0].reply_markup.inline_keyboard for b in row})
        response = await self.send(456,callback="project_backlog:pending:0")
        self.assertIn("fixture/old-ai-tool",response[0].text)
        response = await self.send(456,callback="project_batch")
        self.assertIn("Queued 1",response[0].text)
        response = await self.send(456,callback="project_batch")
        self.assertIn("Queued 0",response[0].text)
        response = await self.send(456,callback="project_source:tg:321:0")
        self.assertIn("restricted",response[0].text)
        response = await self.send(456,callback="project_batch:tg:321")
        self.assertTrue(response[0].show_alert)
        await self.send(456,callback="limit:documents:24:16:apply")
        self.assertEqual(ProjectBacklog(self.store.db).limit(),16)
        self.team.change(456,"editor",self.owners)
        response = await self.send(456,callback="project_backlog:pending:0")
        self.assertTrue(response[0].show_alert)

    async def test_admin_inbox_is_personal_and_search_excludes_restricted_reports(self):
        self.team.change(456, "admin", self.owners)
        self.store.editorial.set_enabled(True)
        self.store.investigation.set_enabled(True)
        post_desk.initialize(self.store.db)
        outbox = Recommendations(self.store.db)
        outbox.subscribe(123, True)
        candidate = editorial_result(self.store, "Shared workflow", 92)
        job, _ = self.store.investigation.request_editorial(candidate, None)
        work = self.store.investigation.take("mock")
        report = report_for(work)
        report["claims"] = report["claims"][:1]
        report["questions"] = []
        report["next_action"] = "review"
        self.store.investigation.complete(work, report, 4)
        outbox.finish(outbox.claim(self.owners).id, "sent")
        response = await self.send(456, callback="box:review:0")
        self.assertIn(f"investigation:report:{job}", {b.callback_data for row in response[0].reply_markup.inline_keyboard for b in row})
        response = await self.send(456, callback=f"move:saved:{job}:X:en")
        self.assertTrue(response[0].reply_markup)
        self.assertEqual(inbox.folders(self.store.db, 456), {job: "saved"})
        self.assertEqual(inbox.folders(self.store.db, 123), {})
        response = await self.send(456, callback="box:saved:0")
        self.assertIn(f"investigation:report:{job}", {b.callback_data for row in response[0].reply_markup.inline_keyboard for b in row})
        with self.store.db:
            self.store.db.execute("UPDATE editorial_inputs SET provenance='authorized_telegram'")
        response = await self.send(456, callback="box:saved:0")
        self.assertNotIn(f"investigation:report:{job}", {b.callback_data for row in response[0].reply_markup.inline_keyboard for b in row})
        response = await self.send(456, callback=f"move:active:{job}:X:en")
        self.assertTrue(response[0].show_alert)
        from scout.bot import search_reports
        from scout.bot_access import role_context
        token = role_context.set("admin")
        try:
            body, buttons = search_reports(self.store.db, "Shared workflow")
            self.assertIn("0", body)
            self.assertNotIn(f"investigation:report:{job}", {b.callback_data for row in buttons.inline_keyboard for b in row})
        finally:
            role_context.reset(token)

    async def test_admin_writing_and_publication_share_owner_ready_draft(self):
        from scout import channel_posts, draft_requests, publication_history
        from scout.bot_access import owner_context, role_context
        from scout.codex_gate import CodexGate
        from scout.local import ScoutError
        from scout.operations import Operations
        from scout.x_publish import Drafts
        from test_post_desk import Writer
        from unittest.mock import Mock

        self.team.change(456, "admin", self.owners)
        self.store.editorial.set_enabled(True)
        self.store.investigation.set_enabled(True)
        post_desk.initialize(self.store.db)
        Operations(self.store.db).configure(codex_calls=8)
        inbox.initialize(self.store.db)
        writer = Writer(CodexGate(self.store.db, self.root, probe=AsyncMock(return_value=True)))
        outbox = Recommendations(self.store.db)
        outbox.subscribe(123, True)
        candidate = editorial_result(self.store, "[Both] Shared workflow", 92)
        job, _ = self.store.investigation.request_editorial(candidate, None)
        work = self.store.investigation.take("mock")
        report = report_for(work)
        report["claims"] = report["claims"][:1]
        report["questions"] = []
        report["next_action"] = "review"
        self.store.investigation.complete(work, report, 4)
        outbox.finish(outbox.claim(self.owners).id, "sent")
        self.assertEqual(await post_desk.prepare(self.store.db, 123, writer), 1)
        token = owner_context.set(self.owners)
        role = role_context.set("admin")
        try:
            copy = post_desk.get_copy(self.store.db, job)
            request = draft_requests.submit(self.store.db, 456,
                f"ask:{job}:en:{draft_requests.fingerprint(copy, 'en')}", "Explain the workflow")
            with self.store.db:
                self.store.db.execute("DELETE FROM bot_writing_days")
            self.assertEqual(await post_desk.prepare(self.store.db, 123, writer), 1)
            self.assertEqual(draft_requests.open_request(self.store.db, 456, request, "view")["state"], "answer")
            with self.assertRaises(ScoutError):
                draft_requests.open_request(self.store.db, 123, request, "view")
            notice = inbox.claim(self.store.db, self.owners | self.team.admins())
            self.assertEqual(notice.user_id, 456)
            inbox.finish(self.store.db, notice.id, "sent")
            with patch.dict("os.environ", SCOUT_PUBLIC_CHANNEL_ID="-100123456789"):
                bot = AsyncMock()
                bot.send_message.return_value.message_id = 9
                _, _, text, preview = channel_posts.preview(self.store.db, 456, job, "en")
                _, _, _, owner_preview = channel_posts.preview(self.store.db, 123, job, "en")
                with self.assertRaises(ScoutError):
                    await channel_posts.publish(bot, self.store.db, 456, job, "en", owner_preview, text)
                with self.assertRaises(ScoutError):
                    await channel_posts.publish(bot, self.store.db, 456, job, "en", preview, text,
                                                authorize=lambda: False)
                bot.send_message.assert_not_awaited()
                await channel_posts.publish(bot, self.store.db, 456, job, "en", preview, text)
                with self.assertRaises(ScoutError):
                    await channel_posts.publish(bot, self.store.db, 123, job, "en", owner_preview, text)
                bot.send_message.assert_awaited_once()
                self.assertEqual(self.store.db.execute("SELECT owner FROM telegram_publication_receipts").fetchone()[0], 456)
                self.assertEqual(len(publication_history.entries(self.store.db, 123)), 1)
            row, url = post_desk.ready_reports(self.store.db, 456)[0]
            text = channel_posts.draft(row, url, "en")
            owner_draft = inbox.x_preview(self.store.db, 123, job, "en", text)
            admin_draft = inbox.x_preview(self.store.db, 456, job, "en", text)
            api = Mock()
            api.identity.return_value = "72"
            api.publish.return_value = "73"
            connect = Mock(return_value=(api, "72"))
            drafts = Drafts(self.store.db)
            await drafts.approve(456, admin_draft["id"], admin_draft["version"], connect)
            with self.assertRaises(ScoutError):
                await drafts.approve(123, owner_draft["id"], owner_draft["version"], connect)
            api.publish.assert_called_once_with(text)
            connect.assert_called_once_with(456)
            self.assertIn(job, publication_history.submitted(self.store.db, 123)[1])
            request = draft_requests.submit(self.store.db, 456,
                f"edit:{job}:en:{draft_requests.fingerprint(copy, 'en')}", "Shorter opening")
            self.team.change(456, "editor", self.owners)
            self.assertNotIn(f"request_{request}", post_desk.writing_batch(self.store.db, 123))
            self.assertEqual(len(publication_history.entries(self.store.db, 123)), 2)
            for actor in (123,456):
                publication_history.record_link(self.store.db, actor, "https://x.com/The_MissAI/status/99")
            self.assertEqual(len(publication_history.entries(self.store.db, 123)), 3)
        finally:
            role_context.reset(role)
            owner_context.reset(token)

    async def test_shared_alerts_require_owner_delivery_and_opt_in(self):
        self.team.change(456, "editor", self.owners)
        self.control.register_user(456)
        self.team.subscribe(456, True)
        self.store.editorial.set_enabled(True)
        self.store.investigation.set_enabled(True)
        outbox = Recommendations(self.store.db)
        outbox.subscribe(123, True)
        candidate = editorial_result(self.store, "Synthetic workflow", 92)
        report_id, _ = self.store.investigation.request_editorial(candidate, None)
        work = self.store.investigation.take("mock")
        self.store.investigation.complete(work, report_for(work), 4)
        self.team.share(self.owners)
        self.assertEqual(outbox.counts(456), {})
        owner_notice = outbox.claim(self.owners)
        outbox.finish(owner_notice.id, "sent")
        self.team.share(self.owners)
        self.team.share(self.owners)
        self.assertEqual(outbox.counts(456), {"pending": 1})
        team_notice = outbox.claim({123, 456}, owners=self.owners)
        self.assertEqual(team_notice.job_id, report_id)
        outbox.finish(team_notice.id, "sent")
        self.team.share(self.owners)
        self.assertEqual(outbox.counts(456), {"sent": 1})
        self.team.change(789, "admin", self.owners)
        self.control.register_user(789)
        self.team.subscribe(789, True)
        self.team.share(self.owners)
        self.assertEqual(outbox.counts(789), {})
        self.assertTrue(self.team.eligible("report", report_id))
        with self.store.db:
            self.store.db.execute("UPDATE editorial_inputs SET provenance='authorized_telegram'")
        self.assertFalse(self.team.eligible("report", report_id))
        self.team.change(456, "remove", self.owners)
        self.assertFalse(outbox.subscribed(456))
