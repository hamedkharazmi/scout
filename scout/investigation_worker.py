"""Bounded research orchestration with no webpage-directed actions."""

import asyncio
import re
import time
from contextlib import nullcontext
from urllib.parse import urlsplit

from .local import ScoutError
from .research_transport import public_request
from .intelligent_research import InvestigationRun
from .public_research import DEFAULT_ALLOWED_HOSTS, PublicFetcher
from .research import (
    Candidate, Claim, ResearchDocument, ResearchFailure, ResearchProvider, Source, build_report, catalog_sources,
    checked_document, normalize, public_assessment, public_attribution, public_url,
)


class PublicResearchProvider:
    """Curated public documentation and GitHub's documented repository API."""

    name = "public"

    def __init__(self, hosts=(), reviewed=()):
        self.hosts = sorted(PublicFetcher(DEFAULT_ALLOWED_HOSTS | {"huggingface.co"} | set(hosts)).allowed_hosts)
        self.reviewed = tuple(reviewed)
        self.reviewed_sources = {}
        self.reviewed_claims = {}
        for entry in self.reviewed:
            for source in entry.sources:
                if source.url in self.reviewed_sources and self.reviewed_sources[source.url] != source:
                    raise ScoutError("A reviewed URL has conflicting source metadata.")
                self.reviewed_sources[source.url] = source
                for claim in entry.claims:
                    key = (source.url, normalize(claim.text))
                    if key in self.reviewed_claims and self.reviewed_claims[key] != claim:
                        raise ScoutError("A reviewed source has conflicting verification rules.")
                    self.reviewed_claims[key] = claim

    async def discover(self, candidate: Candidate) -> tuple[Source, ...]:
        extra = list(catalog_sources(candidate))
        subject = normalize(" ".join(candidate.entities or (candidate.name,)))
        for entry in self.reviewed:
            if any(re.search(r"(?<!\w)" + re.escape(normalize(alias)) + r"(?!\w)", subject)
                   for alias in (entry.name, *entry.entities)):
                extra.extend(entry.sources)
        for source in (*candidate.sources, *extra):
            repo = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/?", source.url)
            if repo and all(part not in (".", "..") for part in repo.groups()):
                extra.append(Source(f"https://api.github.com/repos/{repo[1]}/{repo[2]}", source.kind))
            if len(extra) >= 12:
                break
        return tuple(extra)

    def allows(self, url: str) -> bool:
        return urlsplit(url).hostname in self.hosts

    async def lookup(self, url: str, *, approved=False) -> ResearchDocument | None:
        extra = [urlsplit(public_url(url)).hostname] if approved else []
        data = await self._public_request(url, sorted(set(self.hosts + extra)))
        try:
            if data is not None and data["text"].strip():
                return ResearchDocument(data["url"], data["title"][:300], data["text"][:160_000], time.time(), data.get("published_at"))
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ResearchFailure("invalid_evidence") from None
        return None

    async def search(self, terms: str) -> list[str]:
        data = await self._public_request(terms, ["api.github.com"], "github_search")
        return data["results"] if data else []

    async def _public_request(self, value: str, hosts: list[str], operation="document"):
        data = await public_request(value, hosts, operation)
        if "error" not in data:
            return data
        if data["error"] == "rate_limited":
            raise ResearchFailure("limit", data.get("retry_at"))
        if data["error"] == "fetch_failed":
            raise ResearchFailure("network")
        return None

    def assess(self, source: Source, claim):
        verified = getattr(self, "reviewed_sources", {}).get(source.url)
        if verified:
            cues = self.reviewed_claims.get((source.url, normalize(claim.text)))
            minimum = max(filter(None, (claim.min_published, cues.min_published if cues else None)), default=None)
            return verified, Claim(claim.text, claim.check, cues.supports if cues else (),
                                   cues.contradicts if cues else (), minimum)
        return self.attribute(source), public_assessment(source, claim)

    def attribute(self, source: Source):
        return getattr(self, "reviewed_sources", {}).get(source.url) or public_attribution(source)


class MockResearchProvider:
    name = "mock"

    def __init__(self, documents=None):
        self.documents = documents or {}

    async def discover(self, candidate: Candidate) -> tuple[Source, ...]:
        return catalog_sources(candidate)

    async def lookup(self, url: str) -> ResearchDocument | None:
        document = self.documents.get(url)
        if isinstance(document, ResearchFailure):
            raise document
        return document

    def assess(self, source: Source, claim):
        return source, claim

    def attribute(self, source: Source):
        return source


async def investigate(store, job, provider: ResearchProvider):
    sources = {}
    suggested = await provider.discover(job.candidate)
    for source in (*job.candidate.sources, *suggested):
        try:
            url = public_url(source.url)
        except (ScoutError, AttributeError):
            continue
        if not store.candidate_url_permitted(job, url, getattr(provider, "reviewed_sources", {})):
            continue
        sources.setdefault(url, source)
    documents = []
    seen = set()
    missing = 0
    transient = False
    for source in list(sources.values())[:job.depth]:
        already_checked, document = store.lookup_progress(job, provider.name, source.url)
        if not already_checked:
            document = store.cached(provider.name, source.url)
        if not already_checked and document is None:
            if not store.reserve_fetch(job):
                raise ResearchFailure("budget")
            try:
                approved = store.progress.approval(job.id, source.url)
                if approved and isinstance(provider, PublicResearchProvider):
                    document = await provider.lookup(source.url, approved=True)
                else:
                    document = await provider.lookup(source.url)
            except ResearchFailure as error:
                if error.code != "network":
                    raise
                transient = True
                missing += 1
                continue
            if document is not None:
                if not isinstance(document, ResearchDocument) or not checked_document(source.url, document):
                    raise ResearchFailure("invalid_evidence")
                if document.url != source.url:
                    raise ResearchFailure("invalid_evidence")
                store.cache(provider.name, source.url, document)
        if not already_checked:
            store.save_progress(job, provider.name, source.url, document)
        if document is None:
            missing += 1
            continue
        if document.url in seen:
            continue
        if document.url != source.url:
            raise ResearchFailure("invalid_evidence")
        seen.add(document.url)
        documents.append((source, document))
    if transient and (not documents or job.attempts < 3):
        raise ResearchFailure("network")
    return build_report(job.candidate, documents, missing, provider)


async def run_investigations(store, provider: ResearchProvider, *, timeout=55, once=False,
                             analyst=None, search=None, limits=None, native_mode=None, fixed_claims=False):
    store.recover()
    while True:
        store.enqueue_qualified()
        hold = analyst is not None and store.on_hold("research-analysis-" + analyst.name)
        gate = getattr(analyst, "gate", None)
        job = None if hold or (gate is not None and not gate.available()) else store.take(provider.name)
        if job is None:
            if once:
                return
            await asyncio.sleep(2)
            continue
        started = time.monotonic()

        def elapsed():
            return round((time.monotonic() - started) * 1000)

        try:
            with gate.eligibility(lambda: store.authorized(job.id)) if gate else nullcontext():
                if not store.authorized(job.id):
                    raise ResearchFailure("provider_deferred")
                if analyst is not None:
                    value = await InvestigationRun(store, job, provider, analyst, search, limits,
                                                   native_mode=native_mode, fixed_claims=fixed_claims).run()
                else:
                    async with asyncio.timeout(timeout):
                        value = await investigate(store, job, provider)
        except TimeoutError:
            store.fail(job, provider.name, "timeout", elapsed())
        except asyncio.CancelledError:
            store.fail(job, provider.name, "interrupted", elapsed())
            raise
        except ResearchFailure as error:
            store.fail(job, provider.name, error.code, elapsed(), error.retry_at)
        except Exception:
            store.fail(job, provider.name, "unexpected", elapsed())
        else:
            store.complete(job, value, elapsed())
