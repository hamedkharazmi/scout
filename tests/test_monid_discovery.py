import hashlib
import importlib.util
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from datetime import UTC,datetime
from unittest.mock import Mock,patch

from scout import monid_discovery as m
from scout.bot import callback_view,menu_reply
from scout.project_discovery import ProjectDiscovery,ProjectBacklog
from scout.store import open_store
from scout.operations import utc_start

CONFIG={"enabled":True,"free_confirmed":True,"basis":"Fixture permission for public metadata and links"}
FREE={"type":"PER_CALL","amount":{"value":0,"currency":"USD"}}
REPO="https://github.com/example/fixture"
IDS={"youtube":"ABCDEFGHIJK","reddit":"abc1234","tiktok":"1234567890123456789"}


def response(platform,now,slot=0):
    identifier=IDS[platform]
    url={"youtube":f"https://www.youtube.com/watch?v={identifier}",
         "reddit":f"https://www.reddit.com/r/example/comments/{identifier}/fixture/",
         "tiktok":f"https://www.tiktok.com/@fixture/video/{identifier}"}[platform]
    topic=m.topic_for(utc_start(now),slot)
    row={"id":identifier,"url":url,"title":"Local AI tool","text":"Private fixture text "+REPO,
         "likes":70,"views":5500,"comments":8,"postedAt":datetime.fromtimestamp(now-60,UTC).isoformat()}
    if platform=="reddit":
        row["views"]=None
    return {"runId":"A"*25+str(m.PLATFORMS.index(platform)),"provider":"sft","endpoint":m.ROUTES[platform],
            "status":"COMPLETED","price":FREE,"cost":{"value":0,"currency":"USD"},
            "providerResponse":{"httpStatus":200},"input":m.input_for(platform,topic,slot),
            "createdAt":datetime.fromtimestamp(now,UTC).isoformat(),
            "completedAt":datetime.fromtimestamp(now,UTC).isoformat(),
            "output":{"query":topic,"posts" if platform=="reddit" else "videos":[row,row]}}


class MonidTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        self.store=self.enterContext(open_store(self.root/"fixture.sqlite3"))
        self.db=self.store.db
        self.discovery=m.MonidDiscovery(self.db)
        self.now=time.time()
        (self.root/"monid.discovery").write_text("synthetic_monid_key_123456789")

    def test_first_batch_and_replay_zero_cost_and_link_handoff(self):
        provider=Mock()
        provider.search.side_effect=lambda platform,day,topic:response(platform,self.now)
        result=self.discovery.run(CONFIG,self.root,provider=provider,now=self.now)
        self.assertEqual(result,{p:"ok" for p in m.PLATFORMS})
        self.assertEqual(provider.search.call_count,3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM monid_discovery_items").fetchone()[0],3)
        self.assertEqual(self.db.execute("SELECT sum(cost_zero) FROM monid_discovery_runs").fetchone()[0],3)
        self.assertEqual(self.discovery.run(CONFIG,self.root,provider=provider,now=self.now),
                         {p:"already_attempted" for p in m.PLATFORMS})
        self.assertEqual(provider.search.call_count,3)
        projects=ProjectDiscovery(self.db,{},telegram=[],x=[])
        self.assertEqual(projects.discover_monid_leads()[0],1)
        self.assertEqual(len(ProjectBacklog(self.db).rows()),1)
        self.assertEqual(ProjectBacklog(self.db).rows()[0]["repository"],REPO)
        self.assertEqual(self.db.execute("SELECT count(*) FROM editorial_jobs").fetchone()[0],0)
        # Full body is not saved for title-bearing platforms.
        self.assertEqual(self.discovery.recent("reddit")[0]["title"],"Local AI tool")
        for platform in m.PLATFORMS:
            body,buttons=callback_view(self.store.control,"trending:"+platform,user_id=123)
            self.assertIn("Free search verified",body)
            row=self.discovery.recent(platform)[0]
            item=f"monid_lead:{row['id']}"
            self.assertTrue(any(b.callback_data==item for line in buttons.inline_keyboard for b in line))
            body,_=callback_view(self.store.control,item,user_id=123)
            self.assertIn(REPO,body)
        row=self.discovery.recent("youtube")[0]
        with self.db:
            self.db.execute("UPDATE monid_discovery_items SET project_url=NULL WHERE id=?",(row["id"],))
        menu_reply(self.store.control,123,f"monid_project:{row['id']}","https://github.com/example/another","fixture")
        self.assertEqual(self.discovery.get(row["id"])["project_url"],"https://github.com/example/another")
        with self.db:
            self.discovery.expire(self.now+m.DAY+1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM monid_discovery_items").fetchone()[0],0)
        with self.db:
            self.db.execute("""INSERT INTO monid_discovery_items(platform,external_id,url,title,observed)
                VALUES ('youtube','NEWVIDEO123','https://www.youtube.com/watch?v=NEWVIDEO123','New',?)""",(self.now,))
        self.assertGreater(self.db.execute("SELECT id FROM monid_discovery_items").fetchone()[0],row["id"])
        from scout.local import ScoutError
        with self.assertRaises(ScoutError):
            self.discovery.get(row["id"])

    def test_four_rounds_preserve_original_reservations_and_shared_daily_limit(self):
        day=utc_start(self.now)
        # Slot-specific results use the new larger limits and stable per-slot receipts.
        provider=Mock()
        current=day+60
        provider.search.side_effect=lambda p,d,t,slot=0: response(p,current,slot)
        self.discovery.configure(4)
        for index in range(4):
            current=day+index*21600+60
            with patch("scout.monid_discovery.time.time",return_value=current):
                self.assertEqual(self.discovery.run(CONFIG,self.root,provider=provider,now=current),
                                 {p:"ok" for p in m.PLATFORMS})
                self.assertEqual(self.discovery.run(CONFIG,self.root,provider=provider,now=current),
                                 {p:"already_attempted" for p in m.PLATFORMS})
        self.assertEqual(provider.search.call_count,12)
        self.assertEqual(self.db.execute("SELECT count(*) FROM monid_discovery_runs").fetchone()[0],3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM monid_discovery_rounds").fetchone()[0],9)
        self.assertEqual(sum(row["searches"] for row in self.discovery.daily(day)),12)
        self.assertEqual(m.input_for("reddit","test",1)["body"]["limit"],25)
        self.assertEqual(m.input_for("tiktok","test",1)["body"]["limit"],20)
        self.assertEqual(m.input_for("youtube","test",1)["body"]["limit"],10)
        # Raising and lowering a user's limit does not erase or repeat existing reservations.
        self.discovery.configure(2)
        self.assertEqual(self.discovery.run(CONFIG,self.root,provider=provider,now=current),
                         {p:"already_attempted" for p in m.PLATFORMS})
        self.assertEqual(provider.search.call_count,12)

    def test_document_limit_migration_preserves_previous_value(self):
        self.db.execute("DROP TABLE IF EXISTS project_review_settings")
        self.db.execute("CREATE TABLE project_review_settings(id INTEGER PRIMARY KEY CHECK(id=1),daily_checks INTEGER NOT NULL CHECK(daily_checks BETWEEN 1 AND 48))")
        self.db.execute("INSERT INTO project_review_settings VALUES(1,48)")
        self.db.commit()
        backlog=ProjectBacklog(self.db)
        self.assertEqual(backlog.limit(),48)
        backlog.configure(96)
        self.assertEqual(ProjectBacklog(self.db).limit(),96)
        with self.assertRaises(ValueError):
            backlog.configure(201)

    def test_existing_receipts_are_read_without_new_search(self):
        provider=Mock()
        receipts={p:response(p,self.now)["runId"] for p in m.PLATFORMS}
        provider.result.side_effect=lambda rid:response(next(p for p,v in receipts.items() if v==rid),self.now)
        self.assertEqual(self.discovery.run(CONFIG,self.root,provider=provider,now=self.now,receipts=receipts),
                         {p:"ok" for p in m.PLATFORMS})
        self.assertEqual(provider.result.call_count,3)
        provider.search.assert_not_called()
        self.discovery.run(CONFIG,self.root,provider=provider,now=self.now,receipts=receipts)
        self.assertEqual(provider.result.call_count,3)

    def test_paid_or_limit_response_holds_remaining_platforms(self):
        provider=Mock()
        result=response("youtube",self.now)
        result["cost"]={"value":0.01,"currency":"USD"}
        provider.search.return_value=result
        self.assertEqual(self.discovery.run(CONFIG,self.root,provider=provider,now=self.now),{"youtube":"cost_unconfirmed"})
        self.assertEqual(self.discovery.run(CONFIG,self.root,provider=provider,now=self.now),{"status":"cost_unconfirmed"})
        provider.search.assert_called_once()
        self.assertEqual(self.db.execute("SELECT count(*) FROM monid_discovery_items").fetchone()[0],0)

    def test_api_pins_free_route_and_zero_cost(self):
        api=m.MonidAPI("synthetic")
        detail={"provider":"sft","endpoint":m.ROUTES["reddit"],"price":FREE,"tags":["free"],"method":"POST",
                "input":{"bodyType":"json","body":{"properties":{
                    "query":{"type":"string"},"limit":{"type":"integer","maximum":10},
                    "sort":{"type":"string","enum":["top"]},"postedWithin":{"type":"string","enum":["this-week"]}},
                    "required":["query"]}}}
        with patch.object(api,"_request",side_effect=[detail,{"status":"fixture"}]) as call:
            api.search("reddit",utc_start(self.now),"AI tools")
            self.assertEqual(call.call_args.args[1]["maxCost"],0)
            self.assertEqual(call.call_args.args[1]["input"]["body"]["sort"],"top")
            self.assertIn("scout-monid-v1:",call.call_args.args[2])
        detail["price"]={"type":"PER_RESULT","amount":{"value":0,"currency":"USD"}}
        with patch.object(api,"_request",return_value=detail) as call:
            with self.assertRaisesRegex(m.MonidFailure,"free_price_unconfirmed"):
                api.search("reddit",utc_start(self.now),"AI tools")
            call.assert_called_once()

    def test_snapshot_excludes_monid_metadata_and_old_results_are_not_auto_leads(self):
        provider=Mock()
        old=response("youtube",self.now)
        old["output"]["videos"][0]["postedAt"]=datetime.fromtimestamp(self.now-30*m.DAY,UTC).isoformat()
        provider.search.side_effect=lambda p,d,t: old if p=="youtube" else response(p,self.now)
        self.discovery.run(CONFIG,self.root,provider=provider,now=self.now)
        self.assertIsNone(self.discovery.recent("youtube")[0]["project_url"])
        script=Path(__file__).resolve().parents[1]/"deploy/snapshot.py"
        spec=importlib.util.spec_from_file_location("snapshot_monid",script)
        module=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        source=self.root/"fixture.sqlite3"
        source.chmod(0o600)
        dest=self.root/"backups"/"one.sqlite3"
        module.snapshot(source,dest)
        with sqlite3.connect(dest) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM monid_discovery_items").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT count(*) FROM monid_discovery_runs").fetchone()[0],3)
