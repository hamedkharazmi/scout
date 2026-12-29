"""Private bot localization and navigation, with no live Telegram connection."""

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from string import Formatter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    from aiogram import Bot
    from aiogram.types import CallbackQuery, Chat, Message, Update, User
except ImportError:
    raise unittest.SkipTest("Install Scout's bot extra.") from None

from scout.bot import callback_view, deliver_notification, make_dispatcher, recommendation_message
from scout.bot_language import PERSIAN, language_context
from scout.store import open_store


def labels(markup):
    return {button.callback_data: button.text for row in markup.inline_keyboard for button in row}


class LanguageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.db"
        self.store = self.enterContext(open_store(self.path))
        self.control = self.store.control
        self.bot = Bot("1000:synthetic")
        self.addAsyncCleanup(self.bot.session.close)
        self.dispatcher = make_dispatcher(self.control, 1000, frozenset({123, 456}))

    async def send(self, text, user=123, *, callback=False, origin=1000):
        sender = User(id=user, first_name="Fixture", is_bot=False)
        message = Message(message_id=7, date=datetime.now(UTC), chat=Chat(id=user, type="private"),
                          from_user=User(id=origin, first_name="Scout", is_bot=True) if callback else sender, text=text)
        if callback:
            query = CallbackQuery(id="123", from_user=sender, chat_instance="fixture", data=text, message=message)
            update = Update(update_id=1, callback_query=query)
        else:
            update = Update(update_id=1, message=message)
        with patch.object(Bot, "__call__", AsyncMock(return_value=True)) as api:
            await self.dispatcher.feed_update(self.bot, update)
        self.requests = [call.args[0] for call in api.await_args_list]
        return self.requests[0]

    async def test_switch_persists_only_for_authorized_user(self):
        menu = await self.send("/menu")
        self.assertEqual(len(menu.reply_markup.inline_keyboard), 3)
        self.assertIn("shortlist", labels(menu.reply_markup))
        self.assertIn("desk", labels(menu.reply_markup))
        self.assertIn("settings", labels(menu.reply_markup))
        settings_menu = await self.send("settings", callback=True)
        self.assertIn("stats_activity:0", labels(settings_menu.reply_markup))
        self.assertIn("statistics", labels(settings_menu.reply_markup))
        self.assertIn("فارسی", labels(menu.reply_markup)["language"])
        self.assertIn("language:fa", labels((await self.send("/language")).reply_markup))
        await self.send("language:fa", callback=True, origin=555)
        await self.send("language:fa", callback=True, user=789)
        self.assertEqual(self.control.language(123), "en")
        self.assertEqual(self.control.language(789), "en")
        page = await self.send("language:fa", callback=True)
        self.assertIn("پیشنهادها", page.text)
        picker = self.requests[-1]
        self.assertEqual(picker.scope.chat_id, 123)
        self.assertEqual(picker.commands[1].description, "⭐ ایده‌ها")
        with open_store(self.path) as other:
            self.assertEqual(other.control.language(123), "fa")
        self.assertIn("راهنما", (await self.send("کمک")).text)
        self.assertIn("Picks", labels((await self.send("/menu", 456)).reply_markup)["shortlist"])
        self.assertIn("پیشنهادها", labels((await self.send("منو")).reply_markup)["shortlist"])
        self.assertIn("Picks", labels((await self.send("language:en", callback=True)).reply_markup)["shortlist"])

    async def test_bilingual_shortcuts_and_exact_draft(self):
        self.control.set_language(123, "fa")
        for command, expected in [("ایده‌ها", "ایده"), ("سرنخ ها", "ایکس"), ("گزارش‌ها", "راستی‌آزمایی"),
                                  ("گزارش ۱۹", "شماره"), ("idea 12", "شماره"), ("/limits", "روزانه"),
                                  ("/settings", "تنظیمات"), ("/sources", "منابع"), ("?", "راهنما")]:
            with self.subTest(command=command):
                result = await self.send(command)
                self.assertIn(expected, result.text)
                self.assertTrue(result.protect_content)
        text = "Review {0} · آزمایش می‌شود\nhttps://example.org/Test"
        with patch("scout.bot.x_connection", return_value=(None,"70")):
            draft = await self.send("/x_draft " + text)
        self.assertIn(text, draft.text)
        self.assertEqual(labels(draft.reply_markup)["x_publish:1:1"], "تأیید و انتشار")
        self.assertIn(text, (await self.send("/x_preview ۱")).text)
        self.assertIn("پیش‌نویس", (await self.send("/x_preview ۲")).text)

    async def test_pages_preserve_callbacks_and_translate_labels(self):
        for page in ("home", "guide", "settings", "collection", "alerts", "social_sources", "sources:0",
                     "source_help", "feeds:0", "x_sources:0", "health", "posts", "jobs", "daily_limits",
                     "daily:today", "ai", "investigations", "investigation:list:done", "shortlist",
                     "recommendations", "feedback:candidate:1", "memory", "editorial:usage", "editorial:rules",
                     "editorial:results", "editorial:failed", "draft_help", "add_idea", "candidate_help"):
            with self.subTest(page=page):
                english, original = callback_view(self.control, page, user_id=123)
                self.control.set_language(123, "fa")
                with language_context(self.control, 123):
                    persian, translated = callback_view(self.control, page, user_id=123)
                self.assertNotEqual(english, persian)
                self.assertEqual(labels(original).keys(), labels(translated).keys())
                for label in labels(translated).values():
                    self.assertRegex(label, "[آ-ی]")
        for source, target in PERSIAN.items():
            def fields(text):
                return sorted((name, spec) for _, name, spec, _ in Formatter().parse(text) if name is not None)
            self.assertEqual(fields(source), fields(target), source)

    async def test_alerts_use_recipient_language_preserve_source_content(self):
        self.control.set_language(123, "fa")
        bot = AsyncMock()
        item = SimpleNamespace(id=7, title="Fixture", text="Approve", raw=True, user_id=123, permalink=None)
        with patch.object(self.control, "finish_notification"):
            await deliver_notification(bot, self.control, item)
        self.assertEqual(bot.send_message.await_args.args[1], "پست جدید در Fixture\nApprove")
        item = SimpleNamespace(job_id=4, name="[Both] Example", report={
            "claims": [{"status": "supported", "evidence": [{"url": "https://example.org/docs"}]}],
            "limitations": ["The page limit was reached."],
        })
        with language_context(self.control, 123):
            text, buttons = recommendation_message(item)
        self.assertIn("هر دو", text)
        self.assertIn("تأیید شده", text)
        self.assertIn("سقف تعداد صفحه‌ها", text)
        self.assertIn("https://example.org/docs", text)
        self.assertEqual(labels(buttons)["investigation:decision:4:approve"], "تأیید ایده")
        self.assertIn("1 supported", recommendation_message(item)[0])
