import importlib.util
import json
import sqlite3
import tempfile
import time
import unittest
from datetime import UTC,datetime
from pathlib import Path
from unittest.mock import Mock,patch

from scout.bot import callback_view
from scout.operations import utc_start
from scout.store import open_store
from scout.x_discovery import XDiscovery,rank_search,popular,DAY
from scout.youtube_discovery import YouTubeDiscovery,YouTubeUnavailable
from test_x_discovery import tweet,REPO


class TrendingTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)
        self.store=self.enterContext(open_store(self.path/"fixture.sqlite3"))
        self.db=self.store.db
        self.now=time.time()
        self.youtube=YouTubeDiscovery(self.db)

    def test_youtube_native_order_and_no_duplicate_calls(self):
        key=self.path/"youtube.discovery"
        key.write_text("synthetic_key_for_testing_123")
        config={"enabled":True,"free_confirmed":True,"basis":"Synthetic approved public metadata"}
        provider=Mock()
        published=datetime.fromtimestamp(self.now-120,UTC).isoformat()
        provider.request.side_effect=[
            [{"id":{"videoId":"ABCDEFGHIJK"},"snippet":{"title":"First","channelTitle":"Fixture","publishedAt":published}},
             {"id":{"videoId":"LMNOPQRSTUV"},"snippet":{"title":"Second","channelTitle":"Fixture","publishedAt":published}},
             {"id":{"videoId":"ABCDEFGHIJK"},"snippet":{"title":"Duplicate","channelTitle":"Fixture","publishedAt":published}}],
            [{"id":"LMNOPQRSTUV","statistics":{"viewCount":"1000","likeCount":"30"}},
             {"id":"ABCDEFGHIJK","statistics":{"viewCount":"20","commentCount":"3"}}],
        ]
        self.assertEqual(self.youtube.run(config,self.path,now=self.now,provider=provider),"ok")
        self.assertEqual(provider.request.call_count,2)
        self.assertEqual(provider.request.call_args_list[0].args[1]["order"],"viewCount")
        self.assertEqual([row["video_id"] for row in self.youtube.recent(self.now)],["ABCDEFGHIJK","LMNOPQRSTUV"])
        self.assertEqual(self.youtube.recent(self.now)[0]["views"],20)
        self.assertIsNone(self.youtube.recent(self.now)[0]["likes"])
        self.assertEqual(self.youtube.run(config,self.path,now=self.now,provider=provider),"already_attempted")
        self.assertEqual(provider.request.call_count,2)
        body,buttons=callback_view(self.store.control,"trending:youtube",user_id=123)
        self.assertIn("Views 20",body)
        self.assertEqual(buttons.inline_keyboard[0][0].url,"https://www.youtube.com/watch?v=ABCDEFGHIJK")
        self.assertEqual(self.youtube.run(None,self.path,now=self.now,provider=provider),"not_configured")
        self.assertEqual(self.youtube.recent(self.now),[])

    def test_youtube_requires_free_approval_and_credentials_and_no_retry(self):
        provider=Mock()
        self.assertEqual(self.youtube.run({"enabled":True},self.path,now=self.now,provider=provider),"not_configured")
        config={"enabled":True,"free_confirmed":True,"basis":"Fixture"}
        self.assertEqual(self.youtube.run(config,self.path,now=self.now,provider=provider),"credential_missing")
        provider.request.assert_not_called()
        (self.path/"youtube.discovery").write_text("synthetic_key_for_testing_123")
        provider.request.side_effect=YouTubeUnavailable("http_403")
        self.assertEqual(self.youtube.run(config,self.path,now=self.now,provider=provider),"http_403")
        self.assertEqual(self.youtube.run(config,self.path,now=self.now,provider=provider),"already_attempted")
        provider.request.assert_called_once()

    def test_x_popularity_threshold_and_retention(self):
        discovery=XDiscovery(self.db)
        data={"structuredContent":{"tweets":[
            tweet("1",self.now-10,"Generic announcement",10000),
            tweet("2",self.now-10,"Free tier",80),
            tweet("3",self.now-10,"Open source workflow inference " + REPO,4),
            tweet("4",self.now-10,"Free tier"),
        ]}}
        found,rows=rank_search(data,self.now)
        self.assertEqual(found,4)
        self.assertEqual(rows[0][0],"2")
        self.assertTrue(popular(rows[0][-1]))
        self.assertEqual(rows[0][-1],(80,None,None))
        from scout.control import transaction
        import hashlib
        self.assertTrue(discovery.pick("2",()))
        with transaction(self.db):
            for pid,links,score,expiry,metrics in rows:
                discovery._save(pid,links,expiry,picked=False,rank=score)
                self.db.execute("INSERT INTO x_discovery_metrics VALUES (?,?,?,?,?)",
                                (hashlib.sha256(pid.encode()).hexdigest(),self.now,*metrics))
        body,buttons=callback_view(self.store.control,"trending:x",user_id=123)
        self.assertIn("Likes 80",body)
        self.assertEqual(self.db.execute("SELECT count(*) FROM x_discovery_leads").fetchone()[0],3)
        self.assertIn("x_lead:2",[b.callback_data for line in buttons.inline_keyboard for b in line])
        with transaction(self.db):
            discovery._expire(self.now+DAY+1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM x_discovery_metrics").fetchone()[0],0)
        self.assertFalse(discovery.search_leads())
        self.assertEqual(self.db.execute("SELECT max(rank) FROM x_discovery_leads").fetchone()[0],0)

    def test_snapshot_excludes_transient_trend_metrics(self):
        discovery=XDiscovery(self.db)
        import hashlib
        with self.db:
            discovery._save("123",(),self.now+DAY,picked=False,rank=10)
            self.db.execute("INSERT INTO x_discovery_metrics VALUES (?,?,?,?,?)",
                            (hashlib.sha256(b"123").hexdigest(),self.now,80,20,10))
            self.db.execute("INSERT INTO youtube_discovery_items VALUES (?,?,?,?,?,?,?,?,?)",
                            ("ABCDEFGHIJK","Synthetic","Fixture",self.now-5,self.now,1,50,10,2))
        script=Path(__file__).resolve().parents[1]/"deploy/snapshot.py"
        spec=importlib.util.spec_from_file_location("trend_snapshot",script)
        module=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        source=self.path/"fixture.sqlite3"
        source.chmod(0o600)
        dest=self.path/"backups"/"one.sqlite3"
        module.snapshot(source,dest)
        with sqlite3.connect(dest) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM youtube_discovery_items").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM x_discovery_metrics").fetchone()[0],0)
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0],"ok")
