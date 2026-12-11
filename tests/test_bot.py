import os
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

try:
    from aiogram import Bot
    from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramUnauthorizedError
    from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
    from aiogram.types import CallbackQuery, Chat, Message, Update, User
except ImportError:
    raise unittest.SkipTest("Install Scout's bot extra to test the Bot API.") from None

from scout.bot import bot_config, callback_view, clean_text, deliver_notification, make_dispatcher, parse_backfill
from scout.local import ScoutError

NOW = datetime(2026, 12, 11, tzinfo=UTC)
BOT = User(id=1000, is_bot=True, first_name="Scout")


class BotInputTests(unittest.TestCase):
    def test_backfill_validates_and_normalizes_bounds(self):
        self.assertEqual(
            parse_backfill("/backfill 123 25 2026-12-01 2026-12-03T03:00:00+03:00"),
            (123, 25, "2026-12-01T00:00:00+00:00", "2026-12-03T00:00:00+00:00"),
        )
        for command in (
            "/backfill -1 5", "/backfill 1 0", "/backfill 1 5001",
            "/backfill 1 2 2026-12-12 2026-12-11", "/backfill 1 2 yesterday",
        ):
            with self.subTest(command=command), self.assertRaises(ValueError):
                parse_backfill(command)

    def test_control_characters_are_removed_before_display(self):
        self.assertEqual(clean_text("<b>A\x00\u202e & B</b>"), "<b>A & B</b>")
        self.assertEqual(clean_text("long label", 5), "long…")

    def test_config_requires_explicit_positive_allowlist(self):
        with patch.dict(os.environ, {"SCOUT_BOT_TOKEN": "synthetic", "SCOUT_BOT_USER_IDS": "123,456"}):
            self.assertEqual(bot_config()[1], frozenset({123, 456}))
            with patch.dict(os.environ, {"SCOUT_BOT_USER_IDS": "123,-1"}), self.assertRaises(ScoutError):
                bot_config()
            with patch.dict(os.environ, {"SCOUT_BOT_USER_IDS": ""}), self.assertRaises(ScoutError):
                bot_config()

    def test_replayed_pause_is_an_explicit_setting_and_invalid_actions_do_not_mutate(self):
        control = Mock()
        control.settings.return_value = SimpleNamespace(paused=True, notifications=False, raw=False)
        for _ in range(2):
            callback_view(control, "setting:pause")
        self.assertEqual([call.args for call in control.set_setting.call_args_list], [("paused", True)] * 2)
        for data in ("act:-5:remove", "act:9:bad", "sources:-1", "setting:unknown"):
            with self.assertRaises(ValueError):
                callback_view(control, data)
        control.change_source.assert_not_called()


class BotIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = AsyncMock(return_value=True)
        self.bot = Bot("1000:synthetic")
        self.control = Mock()
        self.control.settings.return_value = SimpleNamespace(paused=False, notifications=False, raw=False)
        self.control.queue_backfill.return_value = (42, True)
        self.dp = make_dispatcher(self.control, BOT.id, frozenset({123}))

    async def asyncTearDown(self):
        await self.bot.session.close()

    def message(self, *, sender=123, chat_id=123, chat_type="private", text="/menu"):
        return Message(
            message_id=5, date=NOW, chat=Chat(id=chat_id, type=chat_type),
            from_user=User(id=sender, is_bot=sender == BOT.id, first_name="Synthetic"), text=text,
        )

    async def process(self, update):
        with patch.object(Bot, "__call__", self.transport):
            await self.dp.feed_update(self.bot, update)
        return [call.args[0] for call in self.transport.await_args_list]

    async def test_only_own_allowlisted_private_chat_can_open_menu(self):
        for sender, chat_id, chat_type in ((124, 124, "private"), (123, 999, "private"), (123, -5, "group")):
            actions = await self.process(Update(update_id=1, message=self.message(sender=sender, chat_id=chat_id, chat_type=chat_type)))
            self.assertEqual(actions, [])
        self.control.register_user.assert_not_called()
        actions = await self.process(Update(update_id=2, message=self.message()))
        self.assertIsInstance(actions[0], SendMessage)
        self.assertTrue(actions[0].protect_content)
        self.control.register_user.assert_called_once_with(123)

    async def test_only_callbacks_on_own_menu_can_mutate(self):
        for sender, origin in ((124, BOT.id), (123, 555)):
            query = CallbackQuery(
                id=str(sender), from_user=User(id=sender, is_bot=False, first_name="Synthetic"),
                chat_instance="test", message=self.message(sender=origin), data="setting:pause",
            )
            actions = await self.process(Update(update_id=3, callback_query=query))
            self.assertIsInstance(actions[-1], AnswerCallbackQuery)
        self.control.set_setting.assert_not_called()
        query = CallbackQuery(
            id="valid", from_user=User(id=123, is_bot=False, first_name="Synthetic"),
            chat_instance="test", message=self.message(sender=BOT.id), data="setting:pause",
        )
        actions = await self.process(Update(update_id=4, callback_query=query))
        self.assertIsInstance(actions[-2], EditMessageText)
        self.control.set_setting.assert_called_once_with("paused", True)

    async def test_backfill_uses_stable_bot_and_update_id(self):
        update = Update(update_id=99, message=self.message(text="/backfill 321 15 2026-12-01"))
        await self.process(update)
        await self.process(update)
        self.assertEqual(
            [call.args for call in self.control.queue_backfill.call_args_list],
            [(321, 15, "2026-12-01T00:00:00+00:00", None, "1000:99")] * 2,
        )


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_explicit_rate_limit_is_retried_and_raw_text_requires_opt_in(self):
        control = Mock()
        bot = SimpleNamespace(send_message=AsyncMock())
        item = SimpleNamespace(
            id=1, user_id=123, title="Synthetic", text="Private fixture",
            permalink="https://t.me/c/21/1", raw=False,
        )
        await deliver_notification(bot, control, item)
        self.assertNotIn(item.text, bot.send_message.await_args.args[1])
        self.assertTrue(bot.send_message.await_args.kwargs["protect_content"])
        control.finish_notification.assert_called_with(1, "sent")
        item.raw = True
        method = SendMessage(chat_id=123, text="Synthetic")
        bot.send_message.side_effect = TelegramRetryAfter(method=method, message="Synthetic", retry_after=17)
        await deliver_notification(bot, control, item)
        self.assertIn(item.text, bot.send_message.await_args.args[1])
        control.finish_notification.assert_called_with(1, "pending", retry_after=17)
        bot.send_message.side_effect = TelegramNetworkError(method=method, message="Synthetic")
        await deliver_notification(bot, control, item)
        control.finish_notification.assert_called_with(1, "uncertain")
        bot.send_message.side_effect = TelegramUnauthorizedError(method=method, message="Synthetic")
        with self.assertRaisesRegex(ScoutError, "rejected the configured bot token"):
            await deliver_notification(bot, control, item)
        control.finish_notification.assert_called_with(1, "pending")
