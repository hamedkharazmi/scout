import base64
import json
from http.client import IncompleteRead
from email.parser import BytesParser
from email.policy import default
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scout import post_images


class CloudflareImageTests(unittest.TestCase):
    def test_free_credential_and_bounded_response(self):
        config = {"account_id":"a"*32,"token":"b"*40,"free_confirmed":True}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, CREDENTIALS_DIRECTORY=directory):
            path = Path(directory)/"cloudflare-images"
            path.write_text(json.dumps({**config,"free_confirmed":False}))
            self.assertIsNone(post_images.credential())
            path.write_text(json.dumps(config))
            self.assertEqual(post_images.credential(),config)
        fixture = b"\xff\xd8\xfffixture"
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.read.return_value = json.dumps({"success":True,"result":{"image":base64.b64encode(fixture).decode()}}).encode()
        with patch.object(post_images,"build_opener",return_value=opener):
            self.assertEqual(post_images.generate(config,"Editorial topic"),("ready",fixture))
            request = opener.open.call_args.args[0]
            self.assertEqual(request.full_url, f"https://api.cloudflare.com/client/v4/accounts/{'a'*32}/ai/run/{post_images.MODEL}")
            multipart = BytesParser(policy=default).parsebytes(
                b"Content-Type: " + request.get_header("Content-type").encode() + b"\r\n\r\n" + request.data)
            self.assertEqual({part.get_param("name",header="content-disposition"):part.get_payload(decode=True).decode()
                              for part in multipart.iter_parts()},
                             {"prompt":"Editorial topic","steps":"25","width":"1024","height":"576"})
            self.assertEqual(post_images.DAILY_LIMIT,2)
            png = b"\x89PNG\r\n\x1a\nfixture"
            response.read.return_value = json.dumps({"success":True,"result":{"image":base64.b64encode(png).decode()}}).encode()
            self.assertEqual(post_images.generate(config,"Editorial topic"),("ready",png))
            self.assertEqual(post_images.image_suffix(png),"png")
            response.read.return_value = b'{"success":true,"result":{"image":"invalid"}}'
            self.assertEqual(post_images.generate(config,"Editorial topic"),("failed",None))
            response.read.side_effect = IncompleteRead(b"partial")
            self.assertEqual(post_images.generate(config,"Editorial topic"),("failed",None))


class CodexImageTests(unittest.IsolatedAsyncioTestCase):
    async def test_codex_primary_and_cloudflare_fallback(self):
        from scout import post_desk
        from scout.recommendations import Recommendations
        from scout.store import open_store
        from test_missai_redesign import editorial_result, report_for

        png = b"\x89PNG\r\n\x1a\ncodex-image-fixture"
        cf_jpg = b"\xff\xd8\xffcf-fallback-fixture"
        cf_config = {"account_id": "a" * 32, "token": "b" * 40, "free_confirmed": True}

        with tempfile.TemporaryDirectory() as tmp:
            with open_store(Path(tmp) / "scout.sqlite3") as store:
                db = store.db
                post_desk.initialize(db)
                post_images.initialize(db)
                store.editorial.set_enabled(True)
                store.investigation.set_enabled(True)
                with db:
                    store.editorial.profiles.new_version("AI tools", "Spam", "manual_edit", 1)
                ed_id = editorial_result(store, "[Both] Codex image test", 95)
                outbox = Recommendations(db)
                outbox.subscribe(123, True)
                job, _ = store.investigation.request_editorial(ed_id, None)
                work = store.investigation.take("mock")
                rep = report_for(work)
                rep["claims"] = rep["claims"][:1]
                rep["questions"] = []
                rep["next_action"] = "review"
                store.investigation.complete(work, rep, 4)
                outbox.finish(outbox.claim(frozenset({123})).id, "sent")
                with db:
                    db.execute(
                        "INSERT INTO bot_post_copies(job_id,requested_at,attempted_at,result) VALUES (?,1,1,?)",
                        (job, json.dumps({
                            "title": "تست تصویر", "summary": "خلاصه", "benefit": "فایده", "caveats": "نکته",
                            "claims": [{"text": "ادعا", "reason": "دلیل"}],
                            "fa": "تست", "en": "Test",
                            "telegram_fa": "متن فارسی\n\nپاراگراف دوم",
                            "telegram_en": "English text\n\nSecond paragraph",
                        }, ensure_ascii=False)),
                    )

                # 1. Codex primary succeeds without touching Cloudflare
                fp, _ = post_images.context(db, 123, job)
                tok = post_images.token(fp, None)
                self.assertTrue(post_images.queue(db, 123, job, tok))

                async def codex_ok(_db, _prompt):
                    return "ready", png

                self.assertTrue(await post_images.process_one(
                    db, {123}, cf_config,
                    request=lambda *_: self.fail("Should not call Cloudflare when Codex succeeds"),
                    codex_request=codex_ok,
                ))
                state, tok2 = post_images.view(db, 123, job)
                self.assertEqual(state, "ready")
                self.assertEqual(post_images.image(db, 123, job, tok2), png)

                # 2. If Codex hits quota, automatically falls back to Cloudflare
                self.assertTrue(post_images.queue(db, 123, job, tok2))

                async def codex_quota(_db, _prompt):
                    return "quota", None

                self.assertTrue(await post_images.process_one(
                    db, {123}, cf_config,
                    request=lambda cfg, prompt: ("ready", cf_jpg),
                    codex_request=codex_quota,
                ))
                state, tok3 = post_images.view(db, 123, job)
                self.assertEqual(state, "ready")
                self.assertEqual(post_images.image(db, 123, job, tok3), cf_jpg)
