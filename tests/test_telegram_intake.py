import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from scout.collection import backfill
from scout.control import transaction
from scout.editorial_worker import run_worker
from scout.investigation_worker import run_investigations
from scout.operations import Operations
from scout.providers import Evaluation, ProviderResult
from scout.recommendations import Recommendations
from scout.research import Candidate, Source
from scout.research_progress import ResearchLimits
from scout.store import Channel, open_store

from test_collection import CHANNEL, FakeTelegram, synthetic_post
from test_intelligent_research import Analyst, FixturePublic, OFFICIAL, cite, find


DIRECT = "Inkferret creates one clip for each selected transcript range."
BACKGROUND = "Inkferret supports transcript editing."
USEFUL = "Inkferret workflow: select transcript ranges to cut interview answers."
WEAK = "Inkferret claims all exported clips have unlimited resolution."
OTHER_CHANNEL = Channel(11, "Collection only", None)


class FixtureEditorial:
    name = "fixture"

    def __init__(self):
        self.calls = []

    async def evaluate(self, item):
        data = json.loads(item.text)
        self.calls.append(data)
        text = data["summary"]
        claim = DIRECT if USEFUL in text else WEAK
        return ProviderResult(Evaluation(90, 90, 80, "workflow", text, ["Candidate merits a check"], [claim], "investigate"))


class TelegramIntakeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "scout.sqlite3"
        self.now = datetime.now(UTC)
        self.since = self.now - timedelta(days=3)
        self.until = self.now + timedelta(days=1)

    def grant(self, store):
        return store.telegram_intake.authorize(CHANNEL.id, "Synthetic test consent", self.since, self.until, self.until)

    def post(self, message, text=USEFUL, *, channel=CHANNEL.id, days=0):
        return replace(synthetic_post(message, channel), text=text,
                       posted_at=self.now + timedelta(days=days, seconds=10 if days == 0 else 0))

    def counts(self, store):
        return tuple(store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in (
            "telegram_posts", "telegram_ai_posts", "editorial_jobs", "investigation_reports", "recommendation_outbox"))

    async def test_live_and_backfill_enter_normal_review_flow_and_replay(self):
        from scout.bot_sources import status
        live = self.post(4, USEFUL + " https://unreviewed.example/private")
        weak = self.post(2, WEAK, days=-1)
        outside = self.post(1, USEFUL, days=-4)
        adapter = FakeTelegram()
        adapter.posts = [weak, outside]
        editor = FixtureEditorial()
        with open_store(self.path) as store:
            store.select_source(CHANNEL, 3)
            store.select_source(OTHER_CHANNEL, 0)
            store.save_posts([weak])  # Existing collection-only row gets evaluated only after an explicit backfill.
            self.grant(store)
            store.editorial.set_enabled(True)
            store.investigation.settings_update(enabled=1, auto=1)
            store.save_posts([live], managed_channel=CHANNEL.id, notify=True)
            store.save_posts([self.post(4, channel=OTHER_CHANNEL.id)], managed_channel=OTHER_CHANNEL.id, notify=True)
            self.assertEqual(self.counts(store), (3, 1, 0, 0, 0))
            await backfill(adapter, store, CHANNEL.id, 2, None, None)
            self.assertEqual(self.counts(store), (4, 2, 0, 0, 0))
            Recommendations(store.db).subscribe(123, True)
            await run_worker(store.editorial, editor, 1, once=True, batch_size=1)
            self.assertEqual(self.counts(store), (4, 2, 2, 0, 0))
            self.assertTrue(all(not item["sources"] and "unreviewed.example" not in item["summary"] for item in editor.calls))

            attrs = store.db.execute("""SELECT t.channel_id,t.message_id,i.provenance FROM telegram_ai_posts t
                JOIN editorial_inputs i ON i.id=t.input_id ORDER BY t.message_id""").fetchall()
            self.assertEqual([tuple(row) for row in attrs], [(10, 2, "authorized_telegram"), (10, 4, "authorized_telegram")])

            public = FixturePublic({OFFICIAL: f"{BACKGROUND}\n{DIRECT}"}, (
                Candidate("Inkferret", "Reviewed synthetic source", (), (), (Source(OFFICIAL, "official"),)),))

            def findings(payload):
                packet = payload["evidence"][0]
                if payload["claims"][0]["text"] == DIRECT:
                    finding = find("C1", cite(packet, DIRECT, "support"))
                else:
                    finding = find("C1", cite(packet, BACKGROUND, "context"))
                return {"findings": [finding]}

            analyst = Analyst(findings)
            await run_investigations(store.investigation, public, once=True, analyst=analyst,
                                     limits=ResearchLimits(pages=1, rounds=1, ai_calls=1))
            self.assertEqual(len(analyst.calls), 2)
            self.assertEqual(self.counts(store), (4, 2, 2, 2, 1))
            self.assertEqual(Recommendations(store.db).counts(123), {"pending": 1})
            scope = status(store.db, "tg", CHANNEL.id, 123)
            self.assertEqual((scope["retained"],scope["linked"],scope["reports"],
                              scope["supported"],scope["sent"]), (3,2,2,1,0))
            positive = store.db.execute("SELECT job_id FROM recommendation_outbox").fetchone()[0]
            report = store.investigation.report(positive)
            self.assertEqual(report["claims"][0]["status"], "supported")
            self.assertEqual(report["original_source"], live.permalink)
            negative = store.db.execute("SELECT job_id FROM investigation_reports WHERE job_id<>?", (positive,)).fetchone()[0]
            self.assertEqual(store.investigation.report(negative)["claims"][0]["status"], "unverified")
            store.editorial.memory.record_feedback("investigation", positive, 123, "approve")
            self.assertEqual(store.db.execute("SELECT count(*) FROM memory_feedback").fetchone()[0], 1)
            self.assertEqual(store.db.execute("SELECT count(*) FROM memory_examples").fetchone()[0], 0)

        with open_store(self.path) as store:
            store.save_posts([live], managed_channel=CHANNEL.id, notify=True)
            await backfill(adapter, store, CHANNEL.id, 2, None, None)
            store.editorial.update_rule("priorities", "Test a later rule version")
            await run_worker(store.editorial, editor, 1, once=True, batch_size=1)
            with transaction(store.db):
                store.investigation._recommend(positive, store.investigation.report(positive))
            self.assertEqual(len(editor.calls), 2)
            self.assertEqual(self.counts(store), (4, 2, 2, 2, 1))
            store.telegram_intake.revoke(CHANNEL.id)
            self.assertIsNone(Recommendations(store.db).claim({123}))
            self.assertEqual(Recommendations(store.db).counts(123), {"skipped": 1})

    async def test_revocation_before_editorial_dispatch_and_before_research(self):
        provider = FixtureEditorial()
        with open_store(self.path) as store:
            store.select_source(CHANNEL, 0)
            self.grant(store)
            store.editorial.set_enabled(True)
            Operations(store.db).configure(editorial_queue=1)
            store.save_posts([self.post(1)])
            original_payloads = store.editorial.batch_payloads

            def revoke_before_dispatch(work):
                store.telegram_intake.revoke(CHANNEL.id)
                return original_payloads(work)

            with patch.object(store.editorial, "batch_payloads", side_effect=revoke_before_dispatch):
                await run_worker(store.editorial, provider, 1, once=True, batch_size=1)
            self.assertEqual(provider.calls, [])
            self.assertTrue(store.control.can_collect(CHANNEL.id))
            self.grant(store)
            store.save_posts([self.post(2)])
            await run_worker(store.editorial, provider, 1, once=True, batch_size=1)
            self.assertEqual(len(provider.calls), 1)
            store.investigation.settings_update(enabled=1, auto=1)
            store.investigation.enqueue_qualified()
            store.telegram_intake.revoke(CHANNEL.id)
            researcher = Analyst(lambda _: self.fail("Revoked Telegram work reached analysis"))
            public = FixturePublic({})
            await run_investigations(store.investigation, public, once=True, analyst=researcher)
            self.assertEqual(researcher.calls, [])
            self.assertEqual(public.lookups, [])
            self.assertEqual(self.counts(store), (2, 2, 2, 0, 0))

    async def test_expiration_and_forwarded_or_link_only_posts_remain_collection_only(self):
        original = self.post(2, days=-1)
        forwarded = replace(self.post(3, days=-1), forwarded=True)
        link_only = self.post(4, "https://unreviewed.example/link-only", days=-1)
        edited = self.post(5, "Current text", days=-1)
        adapter = FakeTelegram()
        adapter.posts = [original, forwarded, link_only, edited]
        with open_store(self.path) as store:
            store.select_source(CHANNEL, 0)
            store.save_posts([replace(edited, text="Obsolete text")])
            self.grant(store)
            store.editorial.set_enabled(True)
            await backfill(adapter, store, CHANNEL.id, 4, None, None)
            self.assertEqual(self.counts(store), (4, 1, 0, 0, 0))
            with store.db:
                store.db.execute("UPDATE telegram_ai_grants SET expires_at=unixepoch('now')-1")
            await run_worker(store.editorial, FixtureEditorial(), 1, once=True, batch_size=1)
            self.assertEqual(self.counts(store), (4, 1, 0, 0, 0))
            self.grant(store)
            await backfill(adapter, store, CHANNEL.id, 4, None, None)
            await run_worker(store.editorial, FixtureEditorial(), 1, once=True, batch_size=1)
            self.assertEqual(self.counts(store), (4, 1, 1, 0, 0))
            self.assertTrue(store.control.change_source(CHANNEL.id, "remove"))
            store.select_source(CHANNEL, 0)
            self.assertFalse(any(grant["active"] for grant in store.telegram_intake.status()))

    async def test_queue_pressure_retries_after_restart_without_duplicate_input(self):
        with open_store(self.path) as store:
            store.select_source(CHANNEL, 0)
            self.grant(store)
            store.editorial.set_enabled(True)
            Operations(store.db).configure(editorial_queue=1)
            store.editorial.admit_fixture("Independent", "An independent blocking candidate.")
            store.save_posts([self.post(2)])
            self.assertEqual(store.telegram_intake.admit(store.editorial), 0)
            self.assertEqual(store.db.execute("SELECT count(*) FROM editorial_inputs").fetchone()[0], 1)
            self.assertEqual(self.counts(store), (1, 1, 1, 0, 0))

        with open_store(self.path) as store:
            editor = FixtureEditorial()
            with patch.object(editor, "evaluate", new=AsyncMock(return_value=ProviderResult(
                Evaluation(0, 0, 0, "other", "Checked locally", ["Test"], [], "discard")
            ))) as evaluate:
                await run_worker(store.editorial, editor, 1, once=True, batch_size=1)
            self.assertEqual(evaluate.await_count, 2)
            self.assertEqual(self.counts(store), (1, 1, 2, 0, 0))
            self.assertEqual(store.telegram_intake.status()[0]["admitted"], 1)
