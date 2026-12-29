import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

try:
    from aiogram import Bot
    from aiogram.methods import AnswerCallbackQuery
    from aiogram.types import CallbackQuery, Chat, Message, Update, User
except ImportError:
    raise unittest.SkipTest("Install Scout's bot extra to test the Bot API.") from None

from scout.bot import make_dispatcher

NOW = datetime(2026, 12, 11, tzinfo=UTC)
BOT = User(id=1000, is_bot=True, first_name="Scout")


class FakeEditorialStore:
    calls = []

    def __init__(self, db):
        self.calls.append(("init", db))

    def status(self):
        return dict(enabled=False, queued=1, running=0, failed=1, completed=3, provider_state="fixture", rule_version=2)

    def rules(self):
        return SimpleNamespace(version=2, priorities="synthetic priority", depriorities="synthetic deprioritization")

    def update_rule(self, field, value):
        self.calls.append(("update", field, value))
        return 3

    def failed_jobs(self, limit):
        return [dict(id=9, input_id=4, rule_version=2, attempts=1, error="synthetic failure")]

    def retry(self, job_id):
        self.calls.append(("retry", job_id))
        return job_id == 9

    def results(self, limit):
        return []

    def set_enabled(self, enabled):
        self.calls.append(("enabled", enabled))


class EditorialBotTests(unittest.IsolatedAsyncioTestCase):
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

    def message(self, *, sender=123, chat_id=123, chat_type="private", text="/menu"):
        return Message(message_id=5, date=NOW, chat=Chat(id=chat_id, type=chat_type),
                       from_user=User(id=sender, is_bot=sender == BOT.id, first_name="Synthetic"), text=text)

    async def process(self, update):
        with patch.object(Bot, "__call__", self.transport), patch("scout.bot.EditorialStore", FakeEditorialStore):
            await self.dp.feed_update(self.bot, update)
        return [call.args[0] for call in self.transport.await_args_list]

    async def test_unauthorized_rule_edits_do_not_construct_store(self):
        for sender, chat_id, chat_type in ((124, 124, "private"), (123, 999, "private"), (123, -2, "group")):
            await self.process(Update(update_id=1, message=self.message(sender=sender, chat_id=chat_id, chat_type=chat_type, text="/rules_set priorities evil")))
        self.assertEqual(FakeEditorialStore.calls, [])
        self.control.register_user.assert_not_called()

    async def test_authorized_rule_edit_and_retry_are_protected_actions(self):
        await self.process(Update(update_id=2, message=self.message(text="/rules_set priorities arbitrary copied post")))
        self.assertEqual(FakeEditorialStore.calls, [])
        await self.process(Update(update_id=3, message=self.message(text="/rules_set priorities tools, affordable")))
        self.assertIn(("update", "priorities", "Useful AI tools. Free or affordable AI capabilities."), FakeEditorialStore.calls)
        FakeEditorialStore.calls.clear()
        for sender, origin in ((124, BOT.id), (123, 555)):
            query = CallbackQuery(id=str(sender), from_user=User(id=sender, is_bot=False, first_name="Synthetic"),
                                  chat_instance="test", message=self.message(sender=origin), data="editorial:retry:9")
            await self.process(Update(update_id=3, callback_query=query))
        self.assertEqual(FakeEditorialStore.calls, [])
        query = CallbackQuery(id="ok", from_user=User(id=123, is_bot=False, first_name="Synthetic"),
                              chat_instance="test", message=self.message(sender=BOT.id), data="editorial:retry:9")
        actions = await self.process(Update(update_id=4, callback_query=query))
        self.assertIsInstance(actions[-1], AnswerCallbackQuery)
        self.assertIn(("retry", 9), FakeEditorialStore.calls)

    async def test_retry_callback_uses_only_failed_job_gate(self):
        query = CallbackQuery(id="no", from_user=User(id=123, is_bot=False, first_name="Synthetic"),
                              chat_instance="test", message=self.message(sender=BOT.id), data="editorial:retry:10")
        await self.process(Update(update_id=5, callback_query=query))
        self.assertIn(("retry", 10), FakeEditorialStore.calls)
