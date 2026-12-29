import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from scout.codex_allowance import auth_state, read_capacity
from scout.codex_isolation import CodexIsolation
from scout.local import ScoutError


def fixture(path,expiry,account="fixture",subject="fixture-user"):
    payload=base64.urlsafe_b64encode(json.dumps({"exp":expiry,"sub":subject}).encode()).decode().rstrip("=")
    path.write_text(json.dumps({"auth_mode":"chatgpt","tokens":{
        "account_id":account,"access_token":"header."+payload+".signature","refresh_token":"synthetic"}}))
    path.chmod(0o600)


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_token_refreshes_same_account_before_readonly_capacity(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"auth.json"
            fixture(path,time.time()-100)
            provider=Mock(verify_installation=AsyncMock())
            provider.isolation.dedicated=Path(folder)
            provider.isolation.auth_file=path
            async def rpc(provider,method,params,*,refresh=False):
                if refresh:
                    self.assertEqual((method,params),("account/read",{"refreshToken":True}))
                    fixture(path,time.time()+3600)
                    return {}
                self.assertEqual(method,"account/rateLimits/read")
                return {"rateLimits":{"credits":{"hasCredits":False},"primary":{"remainingPercent":50},"secondary":{"remainingPercent":20}}}
            with patch("scout.codex_allowance.account_rpc",side_effect=rpc) as calls:
                self.assertTrue(await read_capacity(provider))
                self.assertEqual(calls.await_count,2)
                self.assertTrue(await read_capacity(provider))
                self.assertEqual(calls.await_count,3)

    async def test_changed_account_keeps_allowance_unconfirmed(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"auth.json"
            fixture(path,time.time()-100)
            provider=Mock(verify_installation=AsyncMock())
            provider.isolation.dedicated=Path(folder)
            provider.isolation.auth_file=path
            async def rpc(*args,**kwargs):
                fixture(path,time.time()+3600,subject="different-user")
                return {}
            with patch("scout.codex_allowance.account_rpc",side_effect=rpc) as calls:
                with self.assertRaises(ScoutError):
                    await read_capacity(provider)
                calls.assert_awaited_once()
                with self.assertRaisesRegex(ScoutError,"operator verification"):
                    await read_capacity(provider)
                calls.assert_awaited_once()
                self.assertTrue((Path(folder)/"scout-refresh-pending").exists())

    def test_only_explicit_refresh_mount_is_writable(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            binary=root/"codex"
            host=root/"codex-code-mode-host"
            for executable in (binary,host):
                executable.write_bytes(b"\x7fELF synthetic")
                executable.chmod(0o700)
            dedicated=root/"account"
            dedicated.mkdir(mode=0o700)
            fixture(dedicated/"auth.json",time.time()-1)
            work=root/"work"
            work.mkdir()
            with patch("scout.codex_isolation.shutil.which",return_value="/usr/bin/bwrap"),patch.dict(
                "os.environ",{"SCOUT_CODEX_HOME":str(dedicated)}):
                isolation=CodexIsolation(str(binary),data_dir=root/"state")
                normal=isolation.command(work,[])
                refresh=isolation.auth_refresh_command(work,[])
            self.assertEqual(normal[normal.index("/account/auth.json")-2:normal.index("/account/auth.json")],
                             ["--ro-bind",str(dedicated/"auth.json")])
            self.assertIn(["--bind",str(dedicated),"/account"],[refresh[i:i+3] for i in range(len(refresh)-2)])
            self.assertNotIn("/account/auth.json",refresh)
