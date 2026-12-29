import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

try:
    import aiogram  # noqa: F401
    from aiogram import Bot
    from aiogram.types import Chat, Message, Update, User
except ImportError:
    raise unittest.SkipTest("Install Scout's bot extra to test the Bot API.") from None

from scout.bot import callback_view, investigation_page, make_dispatcher


class FakeInvestigationStore:
    calls = []

    def __init__(self, db):
        self.progress = Mock()
        self.progress.status.return_value = dict(phase="ai_analysis", limits=dict(rounds=2, ai_calls=2, tokens=40000,
            searches=1, pages=3, seconds=150), ai_calls=1, searches=0, pages=1, input_tokens=10500,
            output_tokens=300, duration_ms=4500, evidence=1, stop="Synthetic budget reason.",
            sources=[dict(origin="candidate", url="https://example.org/evidence")])

    def status(self):
        return dict(enabled=True, queued=1, running=1, failed=1, done=1, calls=3, requests=4,
                    duration_ms=1200, call_budget=10, depth=2, hold=None)

    def list_jobs(self, state, limit):
        return [dict(id=7, name="Synthetic research", state=state, error="synthetic failure",
                     depth=1, editorial_id=3)] if state == "failed" else []

    def report(self, job_id):
        return dict(summary="Synthetic summary", practical_value="Synthetic value", limitations=["Synthetic limit"],
                    questions=[], next_action="Review", claims=[dict(text="Synthetic claim", status="unverified",
                    reason="Needs checking", evidence=[dict(url="https://example.org/evidence", excerpt="Synthetic excerpt",
                    kind="primary", credibility="high", checked_at="now"), dict(url="http://bad.example", excerpt="bad")])])

    def job(self, job_id):
        return dict(id=job_id, state="done", editorial_id=3)

    def set_enabled(self, enabled):
        self.calls.append(("enabled", enabled))

    def retry(self, job_id):
        self.calls.append(("retry", job_id))
        return True

    def request_editorial(self, editorial_id, request_key, deeper=False):
        self.calls.append(("request", editorial_id, request_key, deeper))
        return 11, True

    def request_deeper(self, job_id, request_key):
        self.calls.append(("deeper", job_id, request_key))
        return 11, True

    def request_evidence(self, job_id, url, kind, request_key, user_id):
        self.calls.append(("url", job_id, url, kind, request_key, user_id))
        return 12, True

    def decision(self, job_id, user_id, action, feedback=None):
        self.calls.append(("decision", job_id, user_id, action, feedback))


class InvestigationBotTests(unittest.TestCase):
    def setUp(self):
        self.control = Mock()
        self.control.db = object()

    def test_status_is_private_control_overview_and_bounded(self):
        with patch("scout.bot.InvestigationStore", FakeInvestigationStore):
            body, markup = investigation_page(self.control)
        self.assertIn("Queued 1 · Running 1 · Failed 1 · Done 1", body)
        self.assertIn("Reports", [button.text for row in markup.inline_keyboard for button in row])

    def test_report_only_renders_valid_https_evidence(self):
        with patch("scout.bot.InvestigationStore", FakeInvestigationStore):
            body, markup = callback_view(self.control, "investigation:report:9")
            evidence, _ = callback_view(self.control, "investigation:claim:9:1")
        self.assertIn("https://example.org/evidence", evidence)
        self.assertNotIn("http://bad.example", evidence)
        self.assertIn("investigation:decision:9:approve", [b.callback_data for row in markup.inline_keyboard for b in row])

    def test_controls_and_deeper_request_use_stable_keys(self):
        FakeInvestigationStore.calls.clear()
        with patch("scout.bot.InvestigationStore", FakeInvestigationStore):
            callback_view(self.control, "investigation:toggle:0")
            body, _ = callback_view(self.control, "investigation:deeper:9", request_key="callback:unique")
            callback_view(self.control, "investigation:decision:9:hands_on", user_id=123)
        self.assertIn("queued", body)
        self.assertIn(("enabled", False), FakeInvestigationStore.calls)
        self.assertIn(("deeper", 9, "callback:unique"), FakeInvestigationStore.calls)
        self.assertIn(("decision", 9, 123, "hands_on", None), FakeInvestigationStore.calls)

    def test_research_details_show_budgets_sources_evidence_and_report_link(self):
        with patch("scout.bot.InvestigationStore", FakeInvestigationStore):
            body, markup = callback_view(self.control, "investigation:progress:9")
        self.assertIn("Reported tokens 10800/40000 · Evidence 1", body)
        self.assertIn("https://example.org/evidence", body)
        self.assertIn("Synthetic budget reason.", body)
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, "investigation:report:9")


class InvestigationAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_add_url_checks_private_allowlist_and_uses_update_id(self):
        control = Mock()
        control.db.execute.return_value.fetchone.return_value = None
        dispatcher = make_dispatcher(control, 1000, frozenset({123}))
        FakeInvestigationStore.calls.clear()
        transport = AsyncMock(return_value=True)
        command = "/investigation_url 7 official https://example.org/evidence"
        async with Bot("1000:synthetic") as bot:
            with patch.object(Bot, "__call__", transport), patch("scout.bot.InvestigationStore", FakeInvestigationStore):
                for i, (sender, chat, kind) in enumerate(((456, 456, "private"), (123, -5, "group"), (123, 123, "private")), 1):
                    message = Message(message_id=i, date=datetime.now(UTC), chat=Chat(id=chat, type=kind), text=command,
                                      from_user=User(id=sender, is_bot=False, first_name="Synthetic"))
                    await dispatcher.feed_update(bot, Update(update_id=i, message=message))
        self.assertEqual(FakeInvestigationStore.calls, [("url", 7, "https://example.org/evidence", "official", "bot:1000:update:3", 123)])
        self.assertTrue(transport.await_args.args[0].protect_content)

    async def test_investigate_commands_require_own_allowlisted_private_chat(self):
        control = Mock()
        control.db.execute.return_value.fetchone.return_value = None
        dispatcher = make_dispatcher(control, 1000, frozenset({123}))
        FakeInvestigationStore.calls.clear()
        transport = AsyncMock(return_value=True)
        async with Bot("1000:synthetic") as bot:
            with patch.object(Bot, "__call__", transport), patch("scout.bot.InvestigationStore", FakeInvestigationStore):
                for sender, chat in ((456, Chat(id=456, type="private")), (123, Chat(id=-5, type="group"))):
                    message = Message(message_id=1, date=datetime.now(UTC), chat=chat, text="/investigate 7",
                                      from_user=User(id=sender, is_bot=False, first_name="Synthetic"))
                    await dispatcher.feed_update(bot, Update(update_id=1, message=message))
                self.assertEqual(FakeInvestigationStore.calls, [])
                message = Message(message_id=2, date=datetime.now(UTC), chat=Chat(id=123, type="private"),
                                  from_user=User(id=123, is_bot=False, first_name="Operator"), text="/investigate 7")
                await dispatcher.feed_update(bot, Update(update_id=2, message=message))
        self.assertEqual(FakeInvestigationStore.calls, [("request", 7, "bot:1000:update:2", False)])
        self.assertTrue(transport.await_args.args[0].protect_content)


if __name__ == "__main__":
    unittest.main()
