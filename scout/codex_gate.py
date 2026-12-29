"""One durable Codex budget, suspension and process lock shared by both workers."""

import asyncio
import time
from contextlib import ExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar

from .control import transaction
from .local import ScoutError, exclusive_use
from .operations import Operations, utc_start
from .providers import ProviderError


class CodexGate:
    def __init__(self, db, data_dir, probe=None):
        self.db = db
        self.path = data_dir / "scout.codex-call.lock"
        self.probe = probe
        self._policy = ContextVar("codex_source_policy", default=None)

    @contextmanager
    def eligibility(self, policy):
        token = self._policy.set(policy)
        try:
            yield
        finally:
            self._policy.reset(token)

    def permitted(self):
        policy = self._policy.get()
        return policy is None or policy()

    @contextmanager
    def locked(self):
        with ExitStack() as stack:
            try:
                descriptor = stack.enter_context(exclusive_use(self.path))
            except (ScoutError, OSError):
                raise ProviderError("deferred") from None
            yield descriptor

    def blocked(self):
        if Operations(self.db).expired() or self.db.execute("SELECT 1 FROM codex_suspension").fetchone():
            return True
        start = utc_start(time.time())
        budget = self.db.execute("SELECT codex_calls FROM shared_limits").fetchone()[0]
        return bool(budget and self.db.execute("SELECT count(*) FROM codex_calls WHERE started_at>=? AND started_at<?",
                                               (start, start + 86_400)).fetchone()[0] >= budget)

    def available(self):
        if self.blocked():
            return False
        try:
            with self.locked():
                return True
        except ProviderError:
            return False

    def suspended(self):
        return self.db.execute("SELECT since FROM codex_suspension WHERE id=1").fetchone()

    async def confirmed(self, provider):
        from .codex_allowance import read_capacity

        try:
            return await (self.probe(provider) if self.probe else read_capacity(provider)) is True
        except (ScoutError, ProviderError, ValueError, OSError, TimeoutError):
            return False

    def suspend(self):
        self.db.execute("INSERT OR IGNORE INTO codex_suspension VALUES (1,?)", (time.time(),))

    @asynccontextmanager
    async def call(self, provider):
        with self.locked() as descriptor:
            with transaction(self.db):
                # A previous owner cannot still have an inference child once the OS lock is free.
                self.db.execute("UPDATE codex_calls SET finished_at=?, outcome='interrupted' WHERE finished_at IS NULL", (time.time(),))
            if self.blocked() or not self.permitted():
                raise ProviderError("deferred")
            if not await self.confirmed(provider):
                with transaction(self.db):
                    self.suspend()
                raise ProviderError("deferred")
            with transaction(self.db):
                if self.blocked() or not self.permitted():
                    raise ProviderError("deferred")
                call_id = self.db.execute("INSERT INTO codex_calls(started_at) VALUES (?)", (time.time(),)).lastrowid
            outcome = "done"
            try:
                yield descriptor
            except ProviderError as error:
                outcome = error.code
                raise
            except asyncio.CancelledError:
                outcome = "interrupted"
                raise
            except BaseException:
                outcome = "unexpected"
                raise
            finally:
                with transaction(self.db):
                    self.db.execute("UPDATE codex_calls SET finished_at=?, outcome=? WHERE id=?", (time.time(), outcome, call_id))
                    if outcome == "limit":
                        self.suspend()
