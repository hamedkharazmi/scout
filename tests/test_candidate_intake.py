import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.types import Chat, Message, Update, User

from scout.bot import make_dispatcher
from scout.local import ScoutError
from scout.store import open_store


class CandidateIntakeTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_bot_only_queues_local_draft_and_persists_feedback(self):
        fixture = {"name": "Local candidate", "summary": "Independently authored notes about a public tool.",
                   "sources": [{"url": "https://example.org/docs", "kind": "public"}]}
        with tempfile.TemporaryDirectory() as folder, open_store(Path(folder) / "data.sqlite3") as store:
            draft = store.editorial.stage_candidate(fixture)
            self.assertEqual(store.editorial.stage_candidate(fixture), draft)
            self.assertEqual(store.editorial.status()["queued"], 0)
            dispatcher = make_dispatcher(store.control, 1000, frozenset({123}))
            async with Bot("1000:synthetic") as bot:
                with patch.object(Bot, "__call__", AsyncMock(return_value=True)):
                    updates = [(456, f"/submit_candidate {draft}"), (123, "/submit_candidate direct Telegram prose"),
                               (123, f"/submit_candidate {draft}"), (123, f"/submit_candidate {draft}"),
                               (123, "/candidate_feedback 1 hands_on Verify in a test project.")]
                    for n, (sender, text) in enumerate(updates, 1):
                        message = Message(message_id=n, date=datetime.now(UTC), chat=Chat(id=sender, type="private"),
                                          text=text, from_user=User(id=sender, is_bot=False, first_name="Synthetic"))
                        await dispatcher.feed_update(bot, Update(update_id=n, message=message))
                        self.assertEqual(store.editorial.status()["queued"], 0 if n < 3 else 1)
            input_data = store.db.execute("SELECT text, provenance FROM editorial_inputs").fetchone()
            self.assertIn("https://example.org/docs", input_data[0])
            self.assertNotIn("Telegram prose", input_data[0])
            self.assertEqual(input_data[1], "independent_fixture")
            self.assertEqual(store.editorial.candidate_review(1)["decision"], "hands_on")
            self.assertEqual(store.editorial.rules().version, 1)
            fixture["sources"][0]["url"] = "https://t.me/fake/1"
            with self.assertRaises(ScoutError):
                store.editorial.stage_candidate(fixture)
