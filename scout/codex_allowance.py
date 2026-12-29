"""Confirm included ChatGPT allowance through the pinned CLI's read-only app server."""

import asyncio
import base64
import hashlib
import os
import json
import tempfile
import time
from pathlib import Path

from .codex_provider import CONFIG, DISABLED_FEATURES, CodexProvider
from .control import transaction
from .local import ScoutError, private_file
from .operations import CODEX_RESEARCH_HOLD, Operations
from .providers import ProviderError

def included_capacity(payload):
    if not isinstance(payload, dict):
        return False
    snapshot = payload.get("rateLimitsByLimitId")
    rate = snapshot.get("codex") if isinstance(snapshot, dict) else None
    rate = rate or payload.get("rateLimits")
    if not isinstance(rate, dict):
        return False
    credits = rate.get("credits")
    if not isinstance(credits, dict) or credits.get("hasCredits") is not False or credits.get("unlimited") is True:
        return False
    if rate.get("limitReached") or rate.get("rateLimitReached"):
        return False
    for label in ("primary", "secondary"):
        window = rate.get(label)
        if not isinstance(window, dict):
            return False
        remaining = window.get("remainingPercent")
        if remaining is None and type(window.get("usedPercent")) in (int, float):
            remaining = 100 - window["usedPercent"]
        if type(remaining) not in (int, float) or not 0 < remaining <= 100:
            return False
    return True


def auth_state(path):
    """Read only account identity and access-token expiry for refresh scheduling."""
    private_file(path)
    try:
        data=json.loads(path.read_text())
        tokens=data.get("tokens") or {}
        if data.get("auth_mode")!="chatgpt" or not tokens.get("refresh_token"):
            return None
        encoded=tokens["access_token"].split(".")[1]
        payload=json.loads(base64.urlsafe_b64decode(encoded+"="*((-len(encoded))%4)))
        expiry=payload.get("exp")
        account=tokens.get("account_id")
        subject=payload.get("sub")
        if type(expiry) not in (int,float) or not isinstance(account,str) or not account or not isinstance(subject,str) or not subject:
            return None
        return (account,subject),expiry
    except (OSError,ValueError,TypeError,KeyError,IndexError,AttributeError):
        return None


async def account_rpc(provider,method,params,*,refresh=False):
    if refresh and (method!="account/read" or params!={"refreshToken":True}):
        raise ScoutError("Only account refresh may use writable Codex authentication.")
    with tempfile.TemporaryDirectory(prefix="scout-allowance-") as workspace:
        args=[
            "--no-daemon",
            *[part for feature in DISABLED_FEATURES for part in ("--disable",feature)],
            *[part for setting in CONFIG for part in ("-c",setting)],
            "app-server","--listen","stdio://",
        ]
        build=provider.isolation.auth_refresh_command if refresh else provider.isolation.command
        command=build(Path(workspace),args)
        process=await asyncio.create_subprocess_exec(*command,stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
        try:
            async def send(message):
                process.stdin.write(json.dumps(message).encode()+b"\n")
                await process.stdin.drain()

            async def receive(request_id):
                for _ in range(40):
                    line=await process.stdout.readline()
                    if not line:
                        break
                    message=json.loads(line)
                    if isinstance(message,dict) and message.get("id")==request_id and type(message.get("id")) is int:
                        if "error" in message or "result" not in message:
                            break
                        return message["result"]
                raise ScoutError("The Codex allowance request did not return a usable response.")

            async with asyncio.timeout(18):
                await send({"method":"initialize","id":1,
                    "params":{"clientInfo":{"name":"scout-allowance","version":"1.0"}}})
                await receive(1)
                await send({"method":"initialized"})
                request={"method":method,"id":2}
                if params is not None:
                    request["params"]=params
                await send(request)
                return await receive(2)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await asyncio.wait_for(process.wait(),timeout=3)


def identity_digest(state):
    return hashlib.sha256(json.dumps(state[0],separators=(",",":")).encode()).hexdigest()


def confirm_pending_refresh(marker,state):
    private_file(marker)
    if marker.exists():
        if state is None or marker.read_text()!=identity_digest(state):
            raise ScoutError("Codex sign-in refresh needs operator verification.")
        marker.unlink()


async def read_capacity(provider):
    # Both callers (shared gate and recovery) already hold the Codex process lock.
    await provider.verify_installation()
    if provider.isolation.dedicated is not None:
        before=auth_state(provider.isolation.auth_file)
        marker=provider.isolation.dedicated/"scout-refresh-pending"
        confirm_pending_refresh(marker,before)
        if before and before[1]<=time.time()+60:
            # Persist the expected account before the writable refresh, including crash recovery.
            # The marker contains only a hash and never goes into a model sandbox.
            fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0),0o600)
            with os.fdopen(fd,"w") as output:
                output.write(identity_digest(before))
                output.flush()
                os.fsync(output.fileno())
            directory=os.open(marker.parent,os.O_RDONLY|os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            await account_rpc(provider,"account/read",{"refreshToken":True},refresh=True)
            after=auth_state(provider.isolation.auth_file)
            confirm_pending_refresh(marker,after)
            if not after or after[1]<=time.time()+60:
                raise ScoutError("Codex sign-in refresh did not produce a valid access token.")
    return included_capacity(await account_rpc(provider,"account/rateLimits/read",None))


async def recover_allowance(store, data_dir, probe=None):
    """Check cooldown and allowance without racing a running model request."""
    from .codex_gate import CodexGate

    gate = CodexGate(store.db, data_dir)
    try:
        with gate.locked():
            return await _recover_locked(store, data_dir, gate, probe)
    except ProviderError:
        return "Codex is busy. Holds remain in place."


async def _recover_locked(store, data_dir, gate, probe):
    ops = Operations(store.db)
    if not ops.settings()["auto_recover"] or ops.expired():
        return "Automatic Codex recovery is inactive."
    now = time.time()
    suspended = gate.suspended()
    shared = suspended and suspended[0] <= now - 300
    if suspended and not shared:
        return "Codex allowance cooldown is active."
    editorial = store.db.execute("""SELECT h.generation FROM editorial_provider_holds h
        JOIN editorial_calls c ON c.id=h.generation CROSS JOIN editorial_settings s
        WHERE h.provider='codex' AND h.reason='limit' AND (s.enabled=1 OR ?) AND (c.finished_at<=? OR ?)""",
        (bool(shared), now - 300, bool(shared))).fetchone()
    research = store.db.execute("""SELECT until_at FROM investigation_holds CROSS JOIN investigation_settings s
        WHERE provider=? AND (s.enabled=1 OR ?) AND (until_at<=? OR ?)""",
        (CODEX_RESEARCH_HOLD, bool(shared), now, bool(shared))).fetchone()
    if not editorial and not research and not shared:
        return "No eligible Codex limit hold."
    try:
        allowed = await (probe() if probe else read_capacity(CodexProvider(data_dir=data_dir)))
    except (ScoutError, ProviderError, OSError, ValueError, TimeoutError):
        return "Codex capacity check unavailable. Holds remain in place."
    if not allowed:
        return "Included Codex allowance is unavailable or could not be confirmed. Holds remain in place."
    changed = 0
    with transaction(store.db):
        if not ops.settings()["auto_recover"] or ops.expired():
            return "Automatic Codex recovery is inactive."
        if shared:
            changed += store.db.execute("DELETE FROM codex_suspension WHERE since=?", (suspended[0],)).rowcount
        if editorial:
            changed += store.db.execute("""DELETE FROM editorial_provider_holds WHERE provider='codex' AND reason='limit'
                AND generation=? AND ((SELECT enabled FROM editorial_settings)=1 OR ?)""", (editorial[0], bool(shared))).rowcount
        if research:
            changed += store.db.execute("""DELETE FROM investigation_holds WHERE provider=? AND until_at=?
                AND ((SELECT enabled FROM investigation_settings)=1 OR ?)""", (CODEX_RESEARCH_HOLD, research[0], bool(shared))).rowcount
    return f"Released {changed} Codex limit holds after verifying included allowance."
