"""Run the bounded public HTTPS child with its minimal environment."""

import asyncio
import json
import os
import sys
from pathlib import Path

from .research import ResearchFailure


async def public_request(value, hosts, operation="document"):
    child = Path(__file__).with_name("public_research_child.py")
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(child), env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(12):
            result, _ = await proc.communicate(json.dumps((value, hosts, operation)).encode())
    except (TimeoutError, asyncio.CancelledError) as error:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()
        if isinstance(error, asyncio.CancelledError):
            raise
        raise ResearchFailure("timeout") from None
    if proc.returncode:
        raise ResearchFailure("network")
    try:
        data = json.loads(result)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, TypeError):
        raise ResearchFailure("invalid_evidence") from None
