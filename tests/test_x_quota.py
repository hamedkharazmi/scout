import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from scout.local import ScoutError
from scout.store import open_store
from scout.x_quota import XQuota
from scout.x_sources import XSources, X_SOURCES_SCHEMA

DAY = 86_400
START = 20_000 * DAY


class XQuotaTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "scout.sqlite3"

    def test_separate_accounts_and_reserved_credit_survive_restarts(self):
        with patch("scout.x_quota.time.time", return_value=START + 1), open_store(self.path) as store:
            quota = XQuota(store.db)
            sources = XSources(store.db)
            first, second = sources.add("free_fixture"), sources.add("paid_fixture")
            quota.configure("free", "operator", "free", 6, external_buffer=1, backfill_reserve=1, retry_reserve=1, approve=True)
            quota.configure("paid", "delegate", "paid", 2, starts_at=START, ends_at=START + 3 * DAY)
            quota.allocate(first, "free")
            quota.allocate(second, "paid")
            self.assertIsNone(quota.reserve(first, "poll"))
            sources.change(first, "enable")
            sources.change(second, "enable")
            self.assertIsNone(quota.reserve(second, "poll"))
            for _ in range(3):
                self.assertEqual(quota.reserve(first, "poll")[1], "free")
            self.assertIsNone(quota.reserve(first, "poll"))
            self.assertEqual(quota.reserve(first, "backfill")[1], "free")
            self.assertEqual(quota.reserve(first, "retry")[1], "free")
            self.assertIsNone(quota.reserve(first, "retry"))
        with patch("scout.x_quota.time.time", return_value=START + DAY), open_store(self.path) as store:
            quota = XQuota(store.db)
            self.assertEqual(quota.reserve(first, "poll")[1], "free")
            quota.configure("paid", "delegate", "paid", 2, starts_at=START, ends_at=START + 3 * DAY, approve=True)
            self.assertEqual(quota.reserve(second, "poll", 2)[1], "paid")
            self.assertEqual(store.db.execute("SELECT count(*) FROM x_quota_reservations").fetchone()[0], 7)
        with patch("scout.x_quota.time.time", return_value=START + 2 * DAY), open_store(self.path) as store:
            quota = XQuota(store.db)
            self.assertIsNone(quota.reserve(second, "poll"))
            with self.assertRaisesRegex(ScoutError, "active paid billing window"):
                quota.configure("paid", "delegate", "paid", 2, starts_at=START + DAY, ends_at=START + 4 * DAY)
        with patch("scout.x_quota.time.time", return_value=START + 3 * DAY), open_store(self.path) as store:
            quota = XQuota(store.db)
            self.assertIsNone(quota.reserve(second, "poll"))
            quota.configure("paid", "delegate", "paid", 2, starts_at=START + 3 * DAY, ends_at=START + 6 * DAY)
            self.assertEqual(quota.reserve(second, "poll")[1], "paid")
            quota.revoke("paid")
            self.assertIsNone(quota.reserve(second, "poll"))

    def test_legacy_source_migration_removal_and_unique_provider_account(self):
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with sqlite3.connect(self.path) as db:
            db.executescript(X_SOURCES_SCHEMA)
            db.execute("INSERT INTO x_sources VALUES (1, 'existing', 3600, 1, 0)")
        with open_store(self.path) as store:
            quota = XQuota(store.db)
            sources = XSources(store.db)
            self.assertEqual(dict(sources.inspect(1)), {
                "id": 1, "handle": "existing", "interval_seconds": 3600, "monitoring_requested": 1, "account": None,
            })
            quota.configure("free", "operator", "free", 20, approve=True)
            with self.assertRaisesRegex(ScoutError, "already has a credential label"):
                quota.configure("alias", "operator", "free", 20, approve=True)
            # Multiple separately approved Free accounts are supported, each with its own pool.
            quota.configure("free-2", "other-account", "free", 20, approve=True)
            with self.assertRaisesRegex(ScoutError, "without any credential"):
                quota.configure("sk_live_fixture", "second", "free", 20)
            quota.allocate(1, "free")
            self.assertIsNotNone(quota.reserve(1, "poll"))
            sources.change(1, "remove")
            self.assertEqual(sources.add("existing"), 1)
            self.assertIsNone(sources.inspect(1)["account"])
            self.assertIsNone(quota.reserve(1, "poll"))
            free_status = next(a for a in quota.status() if a["label"] == "free")
            self.assertEqual(free_status["charged"], {"poll": 1})

    def test_two_writers_cannot_charge_the_same_last_credit(self):
        with open_store(self.path) as store:
            quota = XQuota(store.db)
            sources = XSources(store.db)
            ids = [sources.add(handle) for handle in ("one", "two")]
            quota.configure("free", "operator", "free", 1, approve=True)
            for source_id in ids:
                sources.change(source_id, "enable")
                quota.allocate(source_id, "free")
        barrier = Barrier(2, timeout=10)

        def reserve(source_id):
            with open_store(self.path) as store:
                barrier.wait()
                return XQuota(store.db).reserve(source_id, "poll")

        with ThreadPoolExecutor(max_workers=2) as executor, patch("scout.x_quota.time.time", return_value=START + 1):
            self.assertEqual(sum(row is not None for row in executor.map(reserve, ids)), 1)

    def test_paid_daily_reset_is_explicit_and_keeps_its_own_ledger(self):
        with patch("scout.x_quota.time.time", return_value=START + DAY - 1), open_store(self.path) as store:
            quota = XQuota(store.db)
            sources = XSources(store.db)
            source = sources.add("fixture")
            sources.change(source, "enable")
            quota.configure("free", "operator", "free", 1, approve=True)
            with self.assertRaisesRegex(ScoutError, "confirmed paid billing window"):
                quota.configure("paid", "delegate", "paid", 1, approve=True)
            quota.configure("paid", "delegate", "paid", 1, daily_utc=True, approve=True)
            quota.allocate(source, "paid")
            self.assertEqual(quota.reserve(source, "poll")[1], "paid")
            self.assertIsNone(quota.reserve(source, "poll"))
            free, paid = quota.status()
            self.assertEqual(free["available"]["poll"], 1)
            self.assertEqual(paid["reset"], "daily_utc")
            with self.assertRaisesRegex(ScoutError, "reset type"):
                quota.configure("paid", "delegate", "paid", 1, starts_at=START, ends_at=START + 3 * DAY)
            with patch("scout.x_quota.time.time", return_value=START + DAY):
                self.assertEqual(quota.reserve(source, "poll")[1], "paid")
                self.assertEqual(store.db.execute("SELECT count(*) FROM x_quota_reservations").fetchone()[0], 2)

    def test_cli_uses_only_metadata_and_can_change_a_source_assignment(self):
        with open_store(self.path) as store:
            source = XSources(store.db).add("fixture")
        environment = {**os.environ, "SCOUT_DATA_DIR": str(self.path.parent)}

        def run(*args):
            result = subprocess.run([sys.executable, "-m", "scout", "x-quota", *args], env=environment,
                                    check=True, capture_output=True, text=True)
            return json.loads(result.stdout)

        status = run("configure", "free", "operator", "free", "20", "--external-buffer", "2", "--approved")
        self.assertEqual(status[0]["available"]["poll"], 18)
        self.assertEqual(run("configure", "free", "operator", "free", "10")[0]["available"]["poll"], 8)
        run("configure", "paid", "delegate", "paid", "30", "--daily-utc")
        run("add-key", "free", "primary")
        run("add-key", "free", "primary")
        run("add-key", "paid", "primary")
        status = run("add-key", "free", "secondary")
        self.assertEqual(status[0]["key_slots"], ["primary", "secondary"])
        self.assertEqual(status[0]["available"]["poll"], 8)
        self.assertEqual(status[1]["key_slots"], ["primary"])
        run("allocate", str(source), "free")
        status = run("remove-key", "free", "primary")
        self.assertEqual(status[0]["key_slots"], ["secondary"])
        self.assertEqual(status[1]["key_slots"], ["primary"])
        with open_store(self.path) as store:
            self.assertEqual(XSources(store.db).inspect(source)["account"], "free")
            self.assertFalse(XSources(store.db).inspect(source)["monitoring_requested"])
            quota = XQuota(store.db)
            with self.assertRaisesRegex(ScoutError, "without any credential"):
                quota.set_key_slot("free", "sk_live_fixture", present=True)
            with self.assertRaisesRegex(ScoutError, "not configured"):
                quota.set_key_slot("missing", "primary", present=True)
        run("allocate", str(source), "off")
        with open_store(self.path) as store:
            self.assertIsNone(XSources(store.db).inspect(source)["account"])

    def test_migrates_legacy_unique_plan_to_allow_multiple_free_accounts(self):
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TABLE x_provider_accounts (
                label TEXT PRIMARY KEY,
                account_ref TEXT NOT NULL UNIQUE,
                plan TEXT NOT NULL UNIQUE CHECK (plan IN ('free', 'paid')),
                credits INTEGER NOT NULL,
                external_buffer INTEGER NOT NULL,
                backfill_reserve INTEGER NOT NULL,
                retry_reserve INTEGER NOT NULL,
                starts_at INTEGER,
                ends_at INTEGER,
                approved INTEGER NOT NULL DEFAULT 0
            )""")
            db.execute("INSERT INTO x_provider_accounts VALUES ('personal-free','owner','free',20,2,1,1,NULL,NULL,1)")
        with open_store(self.path) as store:
            quota = XQuota(store.db)
            quota.configure("free-2", "owner-2", "free", 20, external_buffer=2, backfill_reserve=1, retry_reserve=1, approve=True)
            quota.configure("free-3", "owner-3", "free", 20, external_buffer=2, backfill_reserve=1, retry_reserve=1, approve=True)
            labels = [a["label"] for a in quota.status() if a["plan"] == "free"]
            self.assertEqual(labels, ["free-2", "free-3", "personal-free"])
