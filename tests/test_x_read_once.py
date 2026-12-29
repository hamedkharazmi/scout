import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

from scout.local import ScoutError
from scout.store import open_store
from scout.x_provider import ProviderFailure, TimelinePage, TimelinePost
from scout.x_quota import XQuota
from scout.x_read_once import read_once
from scout.x_sources import XSources


class XReadOnceTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(root)
        self.db = self.enterContext(open_store(path / "scout.sqlite3")).db
        self.credentials = path / "keys"
        directory = self.credentials / "personal-free"
        directory.mkdir(parents=True)
        key = directory / "primary"
        key.write_text("synthetic-key")
        key.chmod(0o600)
        self.sources = XSources(self.db)
        self.source_id = self.sources.add("fixture")
        quota = XQuota(self.db)
        quota.configure("personal-free", "fixture", "free", 1, approve=True)
        quota.allocate(self.source_id, "personal-free")
        quota.set_key_slot("personal-free", "primary", present=True)
        self.provider = Mock()
        self.provider.timeline.return_value = TimelinePage((TimelinePost("42", 0, "fixture text"),), "opaque")
        self.today = datetime.now(UTC).date()

    def read(self, handle="fixture", approval_date=None):
        return read_once(self.db, self.provider, self.credentials, self.source_id,
                         handle, approval_date or self.today)

    def test_one_call_with_monitoring_off_and_no_content_stored(self):
        self.assertEqual(self.read(), {"posts_received": 1, "credits_reserved": 1})
        self.provider.timeline.assert_called_once_with("synthetic-key", "fixture", None, 5)
        self.assertEqual(self.sources.inspect(self.source_id)["monitoring_requested"], 0)
        for table in ("x_collection_state", "x_timeline_posts"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT sum(credits) FROM x_quota_reservations").fetchone()[0], 1)

    def test_requires_current_date_and_exact_handle(self):
        with self.assertRaisesRegex(ScoutError, "current UTC date"):
            self.read(approval_date=self.today - timedelta(days=1))
        with self.assertRaisesRegex(ScoutError, "exact approved source"):
            self.read(handle="another")
        self.provider.timeline.assert_not_called()

    def test_provider_failure_preserves_reservation_and_prevents_retry(self):
        XQuota(self.db).configure("personal-free", "fixture", "free", 3, approve=True)
        self.provider.timeline.side_effect = ProviderFailure("transport")
        with self.assertRaisesRegex(ScoutError, "One credit reserved"):
            self.read()
        with self.assertRaisesRegex(ScoutError, "already has a credit reservation"):
            self.read()
        self.provider.timeline.assert_called_once()

    def test_provider_hold_blocks_dispatch(self):
        with self.db:
            self.db.execute("INSERT INTO x_provider_holds VALUES ('personal-free',unixepoch('now')+600)")
        with self.assertRaisesRegex(ScoutError, "held"):
            self.read()
        self.provider.timeline.assert_not_called()

    def test_rejects_paid_allocation(self):
        quota = XQuota(self.db)
        quota.configure("paid", "paid", "paid", 1, approve=True, daily_utc=True)
        quota.allocate(self.source_id, "paid")
        with self.assertRaisesRegex(ScoutError, "approved Free allocation"):
            self.read()
        self.provider.timeline.assert_not_called()
