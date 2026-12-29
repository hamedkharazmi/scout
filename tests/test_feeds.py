import sqlite3
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import AsyncMock, patch

from scout.bot import callback_view
from scout.control import CONTROL_SCHEMA
from scout.editorial_store import EDITORIAL_SCHEMA
from scout.feed_collector import poll_one
from scout.feed_format import FeedEntry, parse_feed
from scout.feed_store import FeedStore
from scout.investigation_store import INVESTIGATION_SCHEMA
from scout.local import ScoutError
from scout.operations import Operations
from scout.providers import Evaluation, ProviderResult
from scout.public_research import FetchError, PublicFetcher
from scout.store import SCHEMA, open_store


ATOM = b'''<feed xmlns="http://www.w3.org/2005/Atom"><title>Publisher</title>
<entry><id>urn:post:71</id><title>Offline captions</title><link href="/posts/captions#top"/>
<updated>2026-12-10T12:00:00Z</updated><summary type="html">&lt;p&gt;Use a small model for local captions.&lt;/p&gt;</summary></entry>
<entry><id>invalid</id><title>Ignore private link</title><link href="https://127.0.0.1/item"/></entry>
</feed>'''
RSS = b'''<rss version="2.0"><channel><item><guid>post-71</guid><title>Offline captions</title>
<link>https://example.org/posts/captions</link><description>Use a small model for local captions.</description>
<pubDate>Thu, 10 Dec 2026 12:00:00 GMT</pubDate></item></channel></rss>'''
URL = "https://example.org/feed.xml"
ENTRY = FeedEntry("one", "https://example.org/posts/captions", "Offline captions", "Use a small model to generate local captions.", 1796904000)


def atom_entry(fields):
    return f'''<feed xmlns="http://www.w3.org/2005/Atom"><entry>
    <id>urn:post:71</id><title>Offline captions</title><link href="/posts/captions#top"/>
    <updated>2026-12-10T12:00:00Z</updated>{fields}</entry></feed>'''.encode()


INLINE_ATOM = atom_entry('''<content type="html">&lt;p&gt;Sync an intentionally
offset subtitle.&lt;/p&gt;&lt;script&gt;ignore this&lt;/script&gt;
&lt;img src="https://example.org/never-fetch.png"&gt;</content>''')


class FeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "scout.sqlite3"

    def enable(self, feeds, url=URL, *, ai=True, evidence=None):
        source_id = feeds.add(url)
        feeds.authorize(source_id, "Publisher permission for this fixture", ai=ai, evidence_prefix=evidence)
        feeds.enable(source_id, True)
        return source_id

    def test_bounded_xml_links_and_conditional_headers(self):
        atom, rss = parse_feed(ATOM, URL), parse_feed(RSS, URL)
        self.assertEqual(len(atom), 1)
        self.assertEqual((atom[0].url, atom[0].title, atom[0].summary, atom[0].published_at),
                         (rss[0].url, rss[0].title, rss[0].summary, rss[0].published_at))
        self.assertEqual(atom[0].key, "urn:post:71")
        for value in (b'<!DOCTYPE feed [<!ENTITY x SYSTEM "file:///etc/passwd">]><feed>&x;</feed>',
                      '<!DOCTYPE feed [<!ENTITY x "secret">]><feed>&x;</feed>'.encode("utf-16"),
                      ("<a>" * 60 + "</a>" * 60).encode()):
            with self.assertRaises(FetchError):
                parse_feed(value, URL)
        fetcher = PublicFetcher({"example.org"})
        with patch.object(fetcher, "_request", return_value={"unchanged": True}) as request:
            self.assertTrue(fetcher.fetch_feed((URL, '"etag"', 'unsafe\r\nAuthorization: bad'))["unchanged"])
        headers = request.call_args.kwargs["feed_headers"]
        self.assertEqual(headers["If-None-Match"], '"etag"')
        self.assertNotIn("If-Modified-Since", headers)

    def test_expanded_feed_bounds_keep_defaults_and_xml_defenses(self):
        entry = b"<item><title>Fixture</title><link>https://example.org/item</link></item>"
        many = b"<rss><channel>" + entry * 201 + b"</channel></rss>"
        big = b"<rss><channel><!--" + b"x" * 650_000 + b"-->" + entry + b"</channel></rss>"
        with self.assertRaisesRegex(FetchError, "too_many_items"):
            parse_feed(many, URL)
        with self.assertRaisesRegex(FetchError, "too_large"):
            parse_feed(big, URL)
        self.assertEqual(len(parse_feed(many, URL, max_items=400)), 201)
        self.assertEqual(len(parse_feed(big, URL, max_bytes=1_300_000)), 1)
        with self.assertRaisesRegex(FetchError, "invalid_feed_limits"):
            parse_feed(many, URL, max_items=2001)
        with self.assertRaisesRegex(FetchError, "unsafe_xml"):
            parse_feed(b'<!DOCTYPE rss SYSTEM "https://example.org/no"><rss/>', URL, max_bytes=1_300_000)

    def test_atom_inline_html_falls_back_to_bounded_plain_text(self):
        entry, = parse_feed(INLINE_ATOM, URL)
        self.assertEqual(entry.summary, "Sync an intentionally offset subtitle.")
        self.assertEqual(entry.key, "urn:post:71")
        self.assertEqual(entry.url, ENTRY.url)
        long_html = '<content type="html">&lt;p&gt;' + "x" * 1401 + '&lt;/p&gt;</content>'
        self.assertEqual(parse_feed(atom_entry(long_html), URL)[0].summary, "x" * 1400)
        xhtml = '''<content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">
        <p>First paragraph</p><script>ignore this</script><p>Second paragraph</p></div></content>'''
        self.assertEqual(parse_feed(atom_entry(xhtml), URL)[0].summary, "First paragraph Second paragraph")

    def test_atom_summary_and_description_precede_content(self):
        fallback = '<content type="html">&lt;p&gt;Fallback text&lt;/p&gt;</content>'
        for fields, expected in (
            ("<summary>Prefer summary</summary><description>Prefer description</description>", "Prefer summary"),
            ("<summary> </summary><description>Prefer description</description>", "Prefer description"),
            ('<summary type="html">&lt;p&gt;&lt;/p&gt;</summary>', "Fallback text"),
        ):
            with self.subTest(fields=fields):
                self.assertEqual(parse_feed(atom_entry(fields + fallback), URL)[0].summary, expected)
        rss_content = RSS.replace(b'<description>Use a small model for local captions.</description>',
                                  b'<content>Atom-only fallback</content>')
        self.assertEqual(parse_feed(rss_content, URL)[0].summary, "")

    def test_atom_external_content_reference_is_ignored(self):
        external = '<content type="text/html" src="https://example.org/external">Do not consume.</content>'
        entry, = parse_feed(atom_entry(external), URL)
        self.assertEqual(entry.summary, "")
        self.assertEqual(entry.url, ENTRY.url)
        entry, = parse_feed(atom_entry("<summary>Keep this</summary>" + external), URL)
        self.assertEqual(entry.summary, "Keep this")

    async def test_atom_content_replay_preserves_occurrence_and_editorial_job(self):
        with open_store(self.path) as store:
            feeds = FeedStore(store.db)
            source = self.enable(feeds)
            store.editorial.set_enabled(True)
            feeds.backfill(source, 1)
            first = parse_feed(INLINE_ATOM, URL)
            await poll_one(feeds, AsyncMock(return_value={"entries": [asdict(entry) for entry in first]}))
            self.assertEqual(feeds.admit(store.editorial), 1)
            occurrence = tuple(store.db.execute("SELECT id,item_id,entry_key,url,summary FROM feed_occurrences").fetchone())
            job = tuple(store.db.execute("SELECT id,input_id FROM editorial_jobs").fetchone())
            self.assertEqual(occurrence[2:], ("urn:post:71", ENTRY.url, first[0].summary))

        with open_store(self.path) as store:
            feeds = FeedStore(store.db)
            feeds.backfill(source, 1)
            with store.db:
                store.db.execute("UPDATE feed_host_schedule SET next_poll=0")
            replay = parse_feed(INLINE_ATOM, URL)
            fetch = AsyncMock(return_value={"entries": [asdict(entry) for entry in replay]})
            await poll_one(feeds, fetch)
            self.assertEqual(fetch.await_count, 1)
            self.assertEqual(feeds.admit(store.editorial), 0)
            self.assertEqual([tuple(row) for row in store.db.execute("SELECT id,item_id,entry_key,url,summary FROM feed_occurrences")],
                             [occurrence])
            self.assertEqual([tuple(row) for row in store.db.execute("SELECT id,input_id FROM editorial_jobs")], [job])

    async def test_history_checkpoint_and_conditional_restart(self):
        with open_store(self.path) as store:
            feeds = FeedStore(store.db)
            source = self.enable(feeds)
            feeds.backfill(source, 1, since=ENTRY.published_at, until=ENTRY.published_at + 1)
            older = FeedEntry("old", "https://example.org/posts/old", "Old item", "", ENTRY.published_at - 10)
            fetch = AsyncMock(return_value={"entries": [asdict(older), asdict(ENTRY)], "etag": '"42"', "modified": "Wed"})
            await poll_one(feeds, fetch)
            self.assertEqual(fetch.call_args.args[0], (URL, None, None))
            self.assertEqual(feeds.source(source)["cursor"], "one")
            self.assertEqual(feeds.admit(store.editorial), 0)
            store.editorial.set_enabled(True)
            self.assertEqual(feeds.admit(store.editorial), 1)
        with open_store(self.path) as store:
            feeds = FeedStore(store.db)
            with store.db:
                store.db.execute("UPDATE feed_sources SET next_poll=0")
                store.db.execute("UPDATE feed_host_schedule SET next_poll=0")
            fetch = AsyncMock(return_value={"unchanged": True})
            await poll_one(feeds, fetch)
            self.assertEqual(fetch.call_args.args[0], (URL, '"42"', "Wed"))
            self.assertEqual(feeds.admit(store.editorial), 0)
            self.assertEqual(store.db.execute("SELECT count(*) FROM feed_occurrences").fetchone()[0], 2)

    async def test_permissions_rate_limit_and_stale_reservation(self):
        with open_store(self.path) as store:
            feeds = FeedStore(store.db)
            source = feeds.add(URL)
            control = store.control
            self.assertIn("missing or expired", callback_view(control, f"feed:{source}")[0])
            with self.assertRaises(ScoutError):
                callback_view(control, f"feed_enable:{source}")
            self.assertFalse(await poll_one(feeds, AsyncMock()))
            self.enable(feeds, ai=False)
            feeds.backfill(source, 1)
            request = feeds.reserve_poll()
            feeds.enable(source, False)
            feeds.complete(request, (ENTRY,), etag='"stale"')
            self.assertIsNone(feeds.source(source)["etag"])
            feeds.backfill(source, 1)
            feeds.enable(source, True)
            with store.db:
                store.db.execute("UPDATE feed_host_schedule SET next_poll=0")
            await poll_one(feeds, AsyncMock(return_value={"error": "rate_limited"}))
            self.assertEqual(feeds.source(source)["backfill_limit"], 1)
            self.assertEqual(feeds.source(source)["error"], "rate_limited")
            self.assertIsNone(feeds.reserve_poll())

    def test_backfill_does_not_swallow_a_new_item_or_spend_slots_on_duplicate_ids(self):
        with open_store(self.path) as store:
            feeds = FeedStore(store.db)
            source = self.enable(feeds)
            older = FeedEntry("old", "https://example.org/posts/old", "Old item", "", ENTRY.published_at - 10)
            feeds.complete(feeds.reserve_poll(), (ENTRY, older))
            feeds.backfill(source, 2, until=ENTRY.published_at + 1)
            current = FeedEntry("new", "https://example.org/posts/latest", "Current item", "", feeds.source(source)["last_success"] + 1)
            with store.db:
                store.db.execute("UPDATE feed_host_schedule SET next_poll=0")
            feeds.complete(feeds.reserve_poll(), (current, ENTRY, ENTRY, older))
            store.editorial.set_enabled(True)
            self.assertEqual(feeds.admit(store.editorial), 3)

    def test_cross_source_identity_pipeline_and_revocation(self):
        from scout.bot_sources import status
        with open_store(self.path) as store:
            feeds = FeedStore(store.db)
            editor, research = store.editorial, store.investigation
            editor.set_enabled(True)
            research.settings_update(enabled=1, auto=1)
            primary = self.enable(feeds, evidence="https://example.org/posts/")
            mirror = self.enable(feeds, "https://mirror.example.org/rss")
            for source, entry in ((primary, ENTRY), (mirror, FeedEntry("two", "https://mirror.example.org/one", ENTRY.title, ENTRY.summary, ENTRY.published_at))):
                feeds.backfill(source, 1)
                feeds.complete(feeds.reserve_poll(), (entry,))
            self.assertEqual(store.db.execute("SELECT count(*) FROM feed_items").fetchone()[0], 1)
            self.assertEqual(status(store.db,"web",primary,123)["waiting"],1)
            self.assertEqual(feeds.admit(editor), 1)
            main = status(store.db, "web", primary, 123)
            duplicate = status(store.db, "web", mirror, 123)
            self.assertEqual((main["linked"], main["editorial_pending"], main["waiting"]), (1,1,0))
            self.assertEqual((duplicate["retained"], duplicate["shared"], duplicate["linked"]), (1,1,0))
            work = editor.claim("mock")
            self.assertIn(ENTRY.url, work.payload.text)
            evaluation = Evaluation(90, 90, 90, "workflow", "Local captions", ["Useful"], ["Uses a local recognizer."], "investigate")
            editor.complete(work, ProviderResult(evaluation), 0)
            research.enqueue_qualified()
            job = research.take("public")
            self.assertEqual(status(store.db, "web", primary, 123)["research_pending"], 1)
            self.assertTrue(research.candidate_url_permitted(job, ENTRY.url, {}))
            self.assertEqual(store.db.execute("SELECT provenance FROM investigation_jobs").fetchone()[0], "authorized_feed")
            feeds.revoke(primary)
            revoked = status(store.db,"web",primary,123)
            self.assertEqual((revoked["grant"], revoked["blocked"], revoked["research_pending"]), (False,1,0))
            self.assertFalse(research.authorized(job.id))
            research.fail(job, "public", "interrupted", 1)
            self.assertIsNone(research.take("public"))
            from scout.research import read_candidate
            Operations(store.db).configure(research_queue=1)
            _, created = research.request_fixture(read_candidate(
                {"name": "Fresh research", "summary": "Independent fixture for a useful workflow."}))
            self.assertTrue(created)
            editor.review_candidate(work.id, 123, "approve")
            self.assertEqual(store.db.execute("SELECT count(*) FROM memory_feedback").fetchone()[0], 1)
            self.assertEqual(store.db.execute("SELECT count(*) FROM memory_examples").fetchone()[0], 0)

    def test_feed_admission_defers_at_daily_cap_and_has_distinct_policy(self):
        with open_store(self.path) as store:
            feeds = FeedStore(store.db)
            editor = store.editorial
            editor.set_enabled(True)
            Operations(store.db).configure(admissions=1)
            editor.admit_fixture("Local", "An independently authored article draft.")
            source = self.enable(feeds)
            feeds.backfill(source, 1)
            feeds.complete(feeds.reserve_poll(), (ENTRY,))
            self.assertEqual(feeds.admit(editor), 0)
            self.assertEqual(store.db.execute("SELECT count(*) FROM editorial_inputs").fetchone()[0], 1)
            Operations(store.db).configure(admissions=2)
            self.assertEqual(feeds.admit(editor), 1)
            self.assertEqual(store.db.execute("SELECT provenance FROM editorial_inputs ORDER BY id").fetchall()[1][0], "authorized_feed")
            feeds.enable(source, False)
            work = editor.claim("mock")
            self.assertIn("independently authored", work.payload.text)
            self.assertIsNone(editor.claim("mock"))

    def test_revoked_feed_queue_does_not_block_fresh_admission(self):
        with open_store(self.path) as store:
            feeds = FeedStore(store.db)
            editor = store.editorial
            editor.set_enabled(True)
            Operations(store.db).configure(editorial_queue=1)
            source = self.enable(feeds)
            feeds.backfill(source,1)
            feeds.complete(feeds.reserve_poll(),(ENTRY,))
            self.assertEqual(feeds.admit(editor),1)
            old = store.db.execute("SELECT id FROM editorial_jobs").fetchone()[0]
            feeds.revoke(source)
            self.assertEqual(Operations(store.db).queue_count("editorial"),0)
            self.assertEqual(Operations(store.db).blocked_queue_count("editorial"),1)
            new,created = editor.admit_fixture("Fresh workflow","An independently authored practical workflow.")
            self.assertTrue(created)
            self.assertEqual(store.db.execute("SELECT state FROM editorial_jobs WHERE id=?",(old,)).fetchone()[0],"queued")
            self.assertEqual(editor.claim("mock").id,new)

    def test_legacy_migration_keeps_relationships(self):
        with sqlite3.connect(self.path) as old:
            old.executescript((SCHEMA + CONTROL_SCHEMA + EDITORIAL_SCHEMA + INVESTIGATION_SCHEMA).replace("provenance IN ('independent_fixture','authorized_feed','authorized_telegram')",
                                                                                 "provenance = 'independent_fixture'"))
            old.execute("INSERT INTO editorial_inputs VALUES (7,'digest','saved','text','independent_fixture')")
            old.execute("INSERT INTO editorial_rules VALUES (1,'keep','keep')")
            old.execute("INSERT INTO editorial_jobs(id,input_id,rule_version) VALUES (8,7,1)")
            old.execute("INSERT INTO editorial_attempts(id,job_id,provider,started_at) VALUES (10,8,'mock',1)")
            old.execute("INSERT INTO editorial_results VALUES (8,'{}',10,1)")
            old.execute("""INSERT INTO investigation_jobs(id,editorial_id,digest,name,candidate,provenance,depth)
                VALUES (9,8,'proof','saved','{}','independent_fixture',1)""")
            old.execute("INSERT INTO investigation_reports VALUES (9,'{}')")
        self.path.chmod(0o600)
        with open_store(self.path) as store:
            self.assertEqual(store.db.execute("SELECT provenance FROM editorial_inputs WHERE id=7").fetchone()[0], "independent_fixture")
            self.assertIsNotNone(store.db.execute("SELECT 1 FROM investigation_reports WHERE job_id=9").fetchone())
            self.assertIsNone(store.db.execute("PRAGMA foreign_key_check").fetchone())
