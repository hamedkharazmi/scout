"""Run bounded editorial jobs independently of collection and bot polling."""

import asyncio
from contextlib import nullcontext
from dataclasses import asdict
from time import monotonic

from .editorial_store import EditorialStore
from .operations import Operations
from .providers import BatchItem, Provider, ProviderError, valid_evaluation
from .telegram_intake import TelegramIntake
from .x_intake import admit_x


async def run_worker(
    store: EditorialStore, provider: Provider, concurrency: int, *, once=False, batch_size=5, max_wait=20,
):
    store.recover()

    async def heartbeat():
        while True:
            hold = store.provider_hold(provider.name)
            gate = getattr(provider, "gate", None)
            if hold is None and gate is not None and gate.blocked():
                hold = "shared allowance or budget hold"
            enabled = store.status()["enabled"]
            operating = enabled and not Operations(store.db).expired()
            state = f"{provider.name} · {hold or (store.budget_block() or 'ready' if operating else 'paused')}"
            store.set_state(state)
            await asyncio.sleep(5)

    reporter = asyncio.create_task(heartbeat())
    try:
        async with asyncio.TaskGroup() as workers:
            for _ in range(concurrency):
                workers.create_task(consume(store, provider, once=once, batch_size=batch_size, max_wait=max_wait))
    finally:
        reporter.cancel()
        await asyncio.gather(reporter, return_exceptions=True)
        store.set_state("stopped")


async def consume(store: EditorialStore, provider: Provider, *, once: bool, batch_size: int, max_wait: float):
    telegram = TelegramIntake(store.db)
    while True:
        gate = getattr(provider, "gate", None)
        if gate is not None and not gate.available():
            work = ()
        else:
            admit_x(store.db, store)
            telegram.admit(store)
            work = store.claim_batch(provider.name, batch_size, max_wait, flush=once)
        if not work:
            if once:
                return
            await asyncio.sleep(2)
            continue
        started = monotonic()

        def elapsed():
            return round((monotonic() - started) * 1000)

        try:
            payloads = store.batch_payloads(work)
            if not store.authorized(work):
                raise ProviderError("deferred")
            with gate.eligibility(lambda: store.authorized(work)) if gate else nullcontext():
                if len(work) == 1:
                    value = await provider.evaluate(payloads[0])
                    results, errors, usage = {work[0].id: value.evaluation}, {}, value.usage
                else:
                    value = await provider.evaluate_batch([BatchItem(item.id, payload) for item, payload in zip(work, payloads, strict=True)])
                    results, errors, usage = value.results, value.errors, value.usage
            verified = {}
            rejected = {}
            for item in work:
                try:
                    verified[item.id] = valid_evaluation(asdict(results[item.id]))
                except (KeyError, ProviderError, TypeError):
                    reason = errors.get(item.id)
                    rejected[item.id] = reason if isinstance(reason, str) and reason in ProviderError.MESSAGES else "invalid_output"
        except asyncio.CancelledError:
            finish_error(store, work, ProviderError("interrupted"), elapsed())
            raise
        except ProviderError as error:
            finish_error(store, work, error, elapsed())
        except Exception:
            finish_error(store, work, ProviderError("unexpected"), elapsed())
        else:
            store.finish_batch(work, verified, rejected, usage, elapsed(), "partial_output" if rejected else None)


def finish_error(store, work, error, elapsed):
    store.finish_batch(work, {}, {item.id: error.code for item in work}, error.usage, elapsed, error.code)
