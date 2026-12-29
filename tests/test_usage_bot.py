import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

try:
    from aiogram import Bot
    from aiogram.types import CallbackQuery, Chat, Message, Update, User
except ImportError:
    raise unittest.SkipTest("Install Scout's bot extra to test the Bot API.") from None

from scout.bot import callback_view, make_dispatcher

NOW = datetime(2026, 12, 11, tzinfo=UTC)
BOT = User(id=1000, is_bot=True, first_name="Scout")


class FakeEditorialStore:
    calls = []

    def __init__(self, db):
        pass

    def status(self):
        return dict(enabled=True, queued=0, running=0, failed=0, completed=0,
                    provider_state="codex · limit hold", rule_version=1)

    def usage_today(self):
        return dict(calls=12, input_tokens=3000, output_tokens=400,
                    cached_input_tokens=500, duration_ms=12345,
                    call_budget=0, token_budget=9000, filtered=7)

    def limit_generation(self, provider):
        return 5

    def resume_limit(self, provider, generation):
        self.calls.append(("resume", provider, generation))
        return True


class UsageBotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeEditorialStore.calls.clear()
        self.transport = AsyncMock(return_value=True)
        self.bot = Bot("1000:synthetic")
        self.control = Mock()
        self.control.db.execute.return_value.fetchone.return_value = None
        self.control.settings.return_value = SimpleNamespace(paused=False, notifications=False, raw=False)
        self.dp = make_dispatcher(self.control, BOT.id, frozenset({123}))

    async def asyncTearDown(self):
        await self.bot.session.close()

    def message(self, *, sender=BOT.id, chat_id=123, chat_type="private"):
        return Message(message_id=5, date=NOW, chat=Chat(id=chat_id, type=chat_type),
                       from_user=User(id=sender, is_bot=sender == BOT.id, first_name="Synthetic"))

    async def process(self, query):
        with patch.object(Bot, "__call__", self.transport), patch("scout.bot.EditorialStore", FakeEditorialStore):
            await self.dp.feed_update(self.bot, Update(update_id=1, callback_query=query))

    async def test_usage_is_bounded_and_shows_daily_metrics_and_limit_confirmation(self):
        with patch("scout.bot.EditorialStore", FakeEditorialStore):
            body, markup = callback_view(self.control, "editorial:usage")
        for value in ("12", "3,000", "400", "500", "12,345 ms", "Unlimited calls", "9,000 tokens", "Filtered: 7"):
            self.assertIn(value, body)
        labels = [button.text for row in markup.inline_keyboard for button in row]
        self.assertTrue(any("verify" in label.lower() for label in labels))
        with patch("scout.bot.EditorialStore", FakeEditorialStore):
            confirm, buttons = callback_view(self.control, "editorial:resume_limit_confirm")
        self.assertIn("Verify the provider allowance has reset", confirm)
        self.assertIn("editorial:resume_limit:5", [b.callback_data for row in buttons.inline_keyboard for b in row])

    async def test_authorization_guards_usage_reads_and_limit_resume(self):
        for sender, chat_id, chat_type in ((124, 124, "private"), (123, 555, "private"), (123, -5, "group")):
            query = CallbackQuery(id=str(sender), from_user=User(id=sender, is_bot=False, first_name="Synthetic"),
                                  chat_instance="test", message=self.message(chat_id=chat_id, chat_type=chat_type),
                                  data="editorial:resume_limit:5")
            await self.process(query)
        self.assertEqual(FakeEditorialStore.calls, [])

    async def test_confirmed_resume_invokes_only_codex_limit_resume(self):
        query = CallbackQuery(id="ok", from_user=User(id=123, is_bot=False, first_name="Synthetic"),
                              chat_instance="test", message=self.message(), data="editorial:resume_limit:5")
        await self.process(query)
        self.assertEqual(FakeEditorialStore.calls, [("resume", "codex", 5)])


if __name__ == "__main__":
    unittest.main()
