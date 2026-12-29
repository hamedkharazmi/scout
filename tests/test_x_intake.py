import sqlite3
import time
import unittest

from scout.operations import Operations
from scout.store import Store
from scout.x_collection import XCollection
from scout.x_intake import admit_x, record_grant
from scout.x_quota import XQuota
from scout.x_sources import XSources


class XIntakeTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.store = Store(self.db)
        self.editorial = self.store.editorial
        with self.db:
            self.db.execute("UPDATE editorial_settings SET enabled=1")
        sources = XSources(self.db)
        self.source = sources.add("fixture")
        sources.change(self.source, "enable")
        XCollection(self.db).authorize(self.source, 1)
        quota = XQuota(self.db)
        quota.configure("free", "fixture", "free", 20, approve=True)
        quota.allocate(self.source, "free")
        self.now = int(time.time())
        with self.db:
            self.db.executemany("INSERT INTO x_timeline_posts VALUES (?,?,?,?,?,NULL)", [
                (self.source, "42", self.now - 85000, "Synthetic soon-to-expire post", self.now),
                (self.source, "43", self.now - 100, "Synthetic newer post", self.now),
            ])

    def grant(self):
        record_grant(self.db, self.source, "Synthetic allowed model review",
                     self.now - 86400, self.now + 600, self.now + 7200)

    def test_only_approved_input_claimed_first_without_retaining_post_text(self):
        self.assertEqual(admit_x(self.db, self.editorial), 0)
        self.grant()
        self.assertEqual(admit_x(self.db, self.editorial), 2)
        self.assertEqual(admit_x(self.db, self.editorial), 0)
        self.assertFalse(self.db.execute("SELECT 1 FROM editorial_inputs WHERE text LIKE '%Synthetic%post%'").fetchone())
        work = self.editorial.claim("fixture")
        self.assertEqual(work.payload.text, "Synthetic soon-to-expire post")
        self.assertTrue(self.editorial.authorized((work,)))
        XCollection(self.db).delete_post(self.source, "42")
        self.assertFalse(self.editorial.authorized((work,)))

    def test_queue_limit_retry_and_revocation(self):
        self.grant()
        Operations(self.db).configure(editorial_queue=1)
        self.assertEqual(admit_x(self.db, self.editorial), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM editorial_inputs").fetchone()[0], 1)
        with self.db:
            self.db.execute("UPDATE editorial_jobs SET state='done'")
        self.assertEqual(admit_x(self.db, self.editorial), 1)
        with self.db:
            self.db.execute("UPDATE x_ai_grants SET revoked=1")
        self.assertIsNone(self.editorial.claim("fixture"))

    def test_source_stats_count_only_retained_posts_in_their_own_source(self):
        from scout.bot import callback_view
        from scout.bot_access import permitted
        from scout.bot_language import language_context
        from scout.bot_sources import status
        self.grant()
        self.assertEqual(admit_x(self.db,self.editorial),2)
        sources = XSources(self.db)
        other = sources.add("other")
        sources.change(other, "enable")
        XCollection(self.db).authorize(other, 1)
        XQuota(self.db).allocate(other, "free")
        record_grant(self.db, other, "Synthetic duplicate coverage",
                     self.now-86400, self.now+600, self.now+7200)
        with self.db:
            self.db.execute("INSERT INTO x_timeline_posts VALUES (?,?,?,?,?,NULL)",
                            (other, "43", self.now-100, "Synthetic duplicate from another source", self.now))
            self.db.execute("UPDATE x_timeline_posts SET posted_at=? WHERE source_id=? AND post_id='42'",
                            (self.now-86401,self.source))
        main = status(self.db,"x",self.source,123)
        mirror = status(self.db,"x",other,123)
        self.assertEqual((main["retained"],main["linked"],main["editorial_pending"]),(1,1,1))
        self.assertEqual((mirror["retained"],mirror["linked"],mirror["shared"],mirror["waiting"]),(1,0,1,0))
        self.assertTrue(mirror["grant"])
        self.assertEqual(admit_x(self.db,self.editorial),0)
        self.assertFalse(permitted("editor",f"source_stats:x:{self.source}"))
        self.store.control.set_language(123,"fa")
        with language_context(self.store.control,123):
            body,buttons = callback_view(self.store.control,f"source_stats:x:{self.source}",user_id=123)
        self.assertIn("آمار منبع",body)
        self.assertNotIn("Synthetic",body)
        self.assertIn(f"related:x:{self.source}:0",
                      [b.callback_data for row in buttons.inline_keyboard for b in row])
