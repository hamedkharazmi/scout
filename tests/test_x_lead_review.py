import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from scout.bot import x_lead_page, x_leads_page
from scout.project_discovery import ProjectDiscovery, load_catalog
from scout.public_research import FetchError, PublicFetcher
from scout.store import open_store
from scout.x_lead_review import LeadReview
from scout.x_quota import XQuota
from test_x_discovery import CATALOG, README, REPO

PID = "123456789"
OTHER = "https://example.org/docs"


class LeadReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        store = open_store(self.path / "test.sqlite3")
        self.store = store.__enter__()
        self.addCleanup(store.__exit__, None, None, None)
        self.review = LeadReview(self.store.db)
        path = self.path / "catalog.json"
        path.write_text(json.dumps(CATALOG))
        self.projects = ProjectDiscovery(self.store.db, load_catalog(path), telegram=(), x=())
        quota = XQuota(self.store.db)
        quota.configure("free", "free-account", "free", 4, daily_utc=True, approve=True)
        quota.set_key_slot("free", "primary", present=True)

    async def test_search_lead_click_short_link_matches_and_reuses(self):
        db = self.store.db
        from scout.control import transaction
        import time
        with transaction(db):
            self.review.discovery._save(PID, (), time.time() + 600, picked=False)
        _, buttons = x_leads_page(self.store.control)
        self.assertEqual(buttons.inline_keyboard[0][0].callback_data, f"x_lead:{PID}")
        self.assertIn("lookup queued", x_lead_page(self.store.control, PID)[0])
        x_lead_page(self.store.control, PID)
        provider = Mock()
        provider.tool.return_value = {"structuredContent": {"tweet": {
            "id": PID, "text": "Synthetic private fixture https://t.co/Sample",
        }}}
        request = AsyncMock(return_value={"destination": REPO + "?utm_source=x"})
        with patch("scout.x_collection.credential", return_value="synthetic"):
            self.assertEqual(await self.review.run_one("free", self.path, self.projects.catalog,
                                                      provider, request), "review_source")
            self.assertEqual(await self.review.run_one("free", self.path, self.projects.catalog,
                                                      provider, request), "idle")
        provider.tool.assert_called_once_with("synthetic", "twitter-read", {"tweet": PID})
        request.assert_awaited_once_with("https://t.co/Sample", ["t.co"], "x_short_link")
        self.assertEqual(self.review.discovery.attach_projects(self.projects), 1)
        self.store.editorial.set_enabled(True)
        self.store.editorial.update_rule("priorities", "Evaluate synthetic transcripts.")
        self.assertEqual(self.projects.admit(self.store.editorial), 1)
        self.assertEqual(self.projects.admit(self.store.editorial), 0)
        view = x_lead_page(self.store.control, PID)[0]
        self.assertIn(README, view)
        self.assertIn("Candidate #1", view)
        self.assertNotIn("Synthetic private fixture", db.execute("SELECT text FROM editorial_inputs").fetchone()[0])

    async def test_several_matches_wait_for_selection_and_unknown_scope(self):
        self.review.discovery.pick(PID, ())
        self.review.start(PID)
        provider = Mock()
        provider.tool.return_value = {"structuredContent": {"tweet": {"id": PID, "text": REPO + " " + OTHER}}}
        with patch("scout.x_collection.credential", return_value="synthetic"):
            status = await self.review.run_one("free", self.path, self.projects.catalog, provider)
        self.assertEqual(status, "choose")
        self.assertEqual(self.review.discovery.attach_projects(self.projects), 0)
        body, buttons = x_lead_page(self.store.control, PID)
        self.assertIn(OTHER, body)
        self.assertEqual(buttons.inline_keyboard[1][0].callback_data, f"x_lead:{PID}:2")
        self.assertIn("awaits review", x_lead_page(self.store.control, PID, 2)[0])
        self.assertEqual(self.review.discovery.attach_projects(self.projects), 0)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM editorial_jobs").fetchone()[0], 0)

    async def test_known_link_uses_no_free_credit(self):
        self.review.discovery.pick(PID, (README,))
        self.review.start(PID)
        provider = Mock()
        self.assertEqual(await self.review.run_one("free", self.path, self.projects.catalog, provider),
                         "review_source")
        self.assertEqual(self.review.discovery.attach_projects(self.projects), 1)
        provider.tool.assert_not_called()

    def test_short_link_resolves_only_fixed_exact_host(self):
        fetcher = PublicFetcher(["t.co"], max_redirects=0)
        with patch.object(fetcher, "_request", return_value=(301, OTHER, b"", None)) as request:
            self.assertEqual(fetcher.x_short_link("https://t.co/AbC12"), OTHER)
            request.assert_called_once_with("t.co", "/AbC12")
            with self.assertRaises(FetchError):
                fetcher.x_short_link("https://t.co.evil.example/AbC12")
