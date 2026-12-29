import json
import sqlite3
import tempfile
import time
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from scout.local import ScoutError
from scout.x_publish import Drafts, XAPI, connection


class XPublishingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.drafts = Drafts(self.db)
        self.api = Mock()
        self.api.identity.return_value = "72"
        self.api.publish.return_value = "123"
        self.connect = Mock(return_value=(self.api, "72"))

    async def test_revision_exact_text_and_repeat_click(self):
        draft = self.drafts.save(7, "Previous")
        edited = self.drafts.save(7, "Final text\nwith  spacing ", draft["id"])
        with self.assertRaisesRegex(ScoutError, "outdated"):
            await self.drafts.approve(7, draft["id"], draft["version"], self.connect)
        with self.assertRaisesRegex(ScoutError, "unavailable"):
            await self.drafts.approve(8, draft["id"], edited["version"], self.connect)
        self.connect.assert_not_called()
        url = await self.drafts.approve(7, draft["id"], edited["version"], self.connect)
        self.assertEqual(url, "https://x.com/The_MissAI/status/123")
        self.assertEqual(await self.drafts.approve(7, draft["id"], edited["version"], self.connect), url)
        self.api.identity.assert_called_once()
        self.api.publish.assert_called_once_with(edited["text"])

    async def test_identity_mismatch_and_uncertain_write(self):
        draft = self.drafts.save(7, "Test")
        self.api.identity.return_value = "73"
        with self.assertRaisesRegex(ScoutError, "account ID changed"):
            await self.drafts.approve(7, draft["id"], 1, self.connect)
        self.api.publish.assert_not_called()
        self.api.identity.return_value = "72"
        self.api.publish.side_effect = ScoutError("X API did not return a verifiable response.")
        with self.assertRaisesRegex(ScoutError, "could not be confirmed"):
            await self.drafts.approve(7, draft["id"], 1, self.connect)
        with self.assertRaisesRegex(ScoutError, "already attempted"):
            await self.drafts.approve(7, draft["id"], 1, self.connect)
        self.api.publish.assert_called_once()

    async def test_revocation_during_identity_lookup_stops_publication(self):
        draft = self.drafts.save(7, "Approval withdrawn")
        authorized = True

        def identity():
            nonlocal authorized
            authorized = False
            return "72"

        self.api.identity.side_effect = identity
        with self.assertRaises(ScoutError):
            await self.drafts.approve(7, draft["id"], draft["version"], self.connect,
                                      authorize=lambda: authorized)
        self.api.publish.assert_not_called()
        self.assertEqual(self.drafts.get(7, draft["id"])["state"], "draft")

    def test_owner_connection_delegation_keeps_billing_gate(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "connection.json"
            cfg = {"reviewer_id": 7, "billing_approved": True, "expires_at": time.time()+600,
                   "account_id": "72", "access_token": "synthetic"}
            path.write_text(json.dumps(cfg))
            path.chmod(0o600)
            with patch.dict("os.environ", SCOUT_X_PUBLISH_CONNECTION=str(path)):
                with self.assertRaises(ScoutError):
                    connection(8)
                self.assertEqual(connection(8, delegated_owners={7})[1], "72")
                cfg["billing_approved"] = False
                path.write_text(json.dumps(cfg))
                with self.assertRaises(ScoutError):
                    connection(8, delegated_owners={7})

    def test_identity_rejects_other_handle(self):
        api = XAPI("synthetic")
        api.request = Mock(return_value={"id": "72", "username": "another"})
        with self.assertRaisesRegex(ScoutError, "@The_MissAI"):
            api.identity()
