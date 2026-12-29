"""Research contracts, candidate intake, and document-grounded verification."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Protocol
from urllib.parse import urlsplit

from .local import ScoutError

MAX_DEPTH = 6
CHECKS = (
    "existence", "official_sources", "pricing", "limits", "account", "watermark", "features",
    "geography", "license", "reproducibility", "practical_value", "other",
)
KINDS = ("official", "independent", "original", "public")
ACTIONABLE = {
    "pricing": "Check current pricing and free-tier terms.",
    "account": "Confirm account and payment requirements before signing up.",
    "reproducibility": "A human can try the documented steps in a disposable environment.",
}


@dataclass(frozen=True)
class Claim:
    text: str
    check: str = "other"
    supports: tuple[str, ...] = ()
    contradicts: tuple[str, ...] = ()
    min_published: str | None = None


@dataclass(frozen=True)
class Source:
    url: str
    kind: str
    quote: bool = False


@dataclass(frozen=True)
class Candidate:
    name: str
    summary: str
    claims: tuple[Claim, ...]
    entities: tuple[str, ...] = ()
    sources: tuple[Source, ...] = ()
    usefulness: int | None = None

    def fingerprint(self) -> str:
        identity = {
            "entities": list(dict.fromkeys(normalize(entity) for entity in self.entities)),
            "claims": sorted({(normalize(c.text), c.check, c.min_published or "") for c in self.claims}),
            "sources": list(dict.fromkeys((source.url, source.kind, source.quote) for source in self.sources)),
        }
        if not self.entities:
            identity["subject"] = normalize(self.name)
        if not self.claims:
            identity["summary"] = normalize(self.summary)
        return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class ResearchDocument:
    url: str
    title: str
    text: str
    checked_at: float
    published_at: str | None = None


class ResearchFailure(ScoutError):
    messages = {
        "timeout": "The investigation timed out.",
        "network": "A research source is temporarily unavailable.",
        "limit": "The public provider reported a rate limit.",
        "budget": "The daily public-request budget is exhausted.",
        "provider_deferred": "Shared Codex controls or source authorization deferred the investigation.",
        "interrupted": "The investigation was interrupted.",
        "invalid_evidence": "The provider returned evidence that could not be validated.",
        "unexpected": "The investigation stopped unexpectedly.",
    }

    def __init__(self, code: str, retry_at: float | None = None):
        self.code = code
        self.retry_at = retry_at
        super().__init__(self.messages[code])


class ResearchProvider(Protocol):
    name: str

    async def lookup(self, url: str) -> ResearchDocument | None: ...

    async def discover(self, candidate: Candidate) -> tuple[Source, ...]: ...

    def assess(self, source: Source, claim: Claim) -> tuple[Source, Claim]: ...

    def attribute(self, source: Source) -> Source: ...


def normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def public_url(value) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 1024 or any(
        ord(char) < 33 or ord(char) == 127 or char == "\\" for char in value
    ):
        raise ScoutError("Use a bounded public HTTPS source URL.")
    try:
        url = urlsplit(value)
        host = url.hostname
        if (
            url.scheme != "https" or not host or url.netloc != host or "." not in host
            or not re.fullmatch(r"[a-z0-9.-]+", host) or url.query or url.fragment
            or any(host == domain or host.endswith("." + domain) for domain in ("t.me", "telegram.me", "telegram.org", "telegra.ph"))
        ):
            raise ValueError
    except ValueError:
        raise ScoutError("Use a public HTTPS URL without credentials, a query, or a fragment.") from None
    return value


def text_field(value, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise ScoutError("A research field is empty, missing, or too long.")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ScoutError("Research data must contain valid Unicode.") from None
    return value.strip()


def date_value(value):
    try:
        return date.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def read_candidate(payload) -> Candidate:
    if not isinstance(payload, dict):
        raise ScoutError("Supply a JSON candidate object.")
    try:
        claims = payload.get("claims", [])
        sources = payload.get("sources", [])
        entities = payload.get("entities", [])
        if not isinstance(claims, list) or len(claims) > 12 or not isinstance(sources, list) or len(sources) > MAX_DEPTH:
            raise ValueError
        if not isinstance(entities, list) or len(entities) > 8:
            raise ValueError
        parsed = []
        for item in claims:
            check = item.get("check", "other")
            supplied = item.get("min_published")
            minimum = date_value(supplied)
            if check not in CHECKS or (supplied is not None and minimum is None):
                raise ValueError
            cues = []
            for key in ("supports", "contradicts"):
                values = item.get(key, [])
                if not isinstance(values, list) or len(values) > 4:
                    raise ValueError
                cues.append(tuple(text_field(value, 180) for value in values))
            if set(map(normalize, cues[0])) & set(map(normalize, cues[1])):
                raise ValueError
            parsed.append(Claim(text_field(item["text"], 480), check, *cues, minimum.isoformat() if minimum else None))
        selected_sources = []
        for source in sources:
            kind = source["kind"]
            quote = source.get("quote", False)
            if kind not in KINDS or type(quote) is not bool:
                raise ValueError
            selected_sources.append(Source(public_url(source["url"]), kind, quote))
        usefulness = payload.get("usefulness")
        if usefulness is not None and (type(usefulness) is not int or not 0 <= usefulness <= 100):
            raise ValueError
        return Candidate(
            text_field(payload["name"], 120), text_field(payload["summary"], 1600), tuple(parsed),
            tuple(text_field(entity, 100) for entity in entities), tuple(selected_sources), usefulness,
        )
    except (KeyError, ValueError, TypeError, AttributeError):
        raise ScoutError("Invalid research candidate fields. See the investigation fixture format.") from None


CATALOG = {
    "python asyncio": Source("https://docs.python.org/3.11/library/asyncio-task.html", "official"),
    "python taskgroup": Source("https://docs.python.org/3.11/library/asyncio-task.html", "official"),
    "ollama": Source("https://github.com/ollama/ollama", "official"),
    "hugging face": Source("https://huggingface.co/docs/hub/index", "official"),
}


def editorial_candidate(name: str, text: str, evaluation: dict, *, infer_claims=True) -> Candidate:
    """Turn editorial claim suggestions into individual unverified checks."""
    if text.lstrip().startswith("{"):
        try:
            parsed = read_candidate(json.loads(text))
        except (ValueError, ScoutError):
            pass
        else:
            extracted = tuple(Claim(value[:480], claim_topic(value)) for value in evaluation.get("claims", [])[:8]
                              if isinstance(value, str) and value.strip())
            return Candidate(parsed.name, parsed.summary, parsed.claims or extracted, parsed.entities, parsed.sources,
                             evaluation.get("usefulness_score"))
    name = name.replace("\x00", "").strip() or "Synthetic fixture"
    summary = (evaluation.get("summary") or name).replace("\x00", "").strip() or name
    entities = tuple(name for name in CATALOG if name in normalize(text + " " + summary))
    links = []
    for url in re.findall(r"https://[^\s<>\"']+", text[:12_000])[:MAX_DEPTH]:
        try:
            links.append(Source(public_url(url.rstrip(".,)")), "original"))
        except ScoutError:
            continue
    values = [
        value.replace("\x00", "").strip()[:480] for value in evaluation.get("claims", [])
        if isinstance(value, str)
    ]
    if infer_claims and not any(values):
        values = [
            sentence.strip() for sentence in re.split(r"(?<=[.!?])\s+|\n", text)
            if 18 <= len(sentence.strip()) <= 350 and re.search(
                r"\b(?:is|are|has|supports|requires|offers|uses|was)\b", sentence, re.IGNORECASE
            ) and not sentence.rstrip().endswith("?") and "https://" not in sentence
        ][:8]
    claims = tuple(Claim(value, claim_topic(value)) for value in dict.fromkeys(values) if value)[:12]
    return Candidate(name[:120], summary[:1600], claims, entities, tuple(links), evaluation.get("usefulness_score"))


def claim_topic(text: str) -> str:
    patterns = (
        ("pricing", r"\b(?:free|paid|pricing|price|cost)\b"),
        ("license", r"\b(?:license|licensed|open.source)\b"),
        ("limits", r"\b(?:rate limit|quota|unlimited|requests per)\b"),
        ("account", r"\b(?:payment|credit card|account)\b"),
        ("watermark", r"\bwatermark\b"),
        ("geography", r"\b(?:country|countries|regions|geographic)\b"),
        ("reproducibility", r"\b(?:reproduce|reproducible|tutorial|steps)\b"),
        ("features", r"\b(?:supports|features|was added|models?)\b"),
    )
    return next((kind for kind, pattern in patterns if re.search(pattern, text, re.IGNORECASE)), "other")


def catalog_sources(candidate: Candidate) -> tuple[Source, ...]:
    return tuple(CATALOG[normalize(entity)] for entity in candidate.entities if normalize(entity) in CATALOG)


def public_attribution(source: Source) -> Source:
    approved = {entry.url for entry in CATALOG.values()} | {"https://api.github.com/repos/ollama/ollama"}
    kind = "official" if source.url in approved else ("original" if source.kind == "original" else "public")
    return Source(source.url, kind)


def public_assessment(source: Source, claim: Claim) -> Claim:
    """Use independently configured claim cues for reviewed public evidence."""
    python_asyncio = "https://docs.python.org/3.11/library/asyncio-task.html"
    github_ollama = "https://api.github.com/repos/ollama/ollama"
    cues = {
        (python_asyncio, "asyncio taskgroup was added in python 3.11."):
            (("new in version 3.11: asyncio.taskgroup",), ()),
        (python_asyncio, "asyncio taskgroup was added in python 3.10."):
            ((), ("new in version 3.11: asyncio.taskgroup",)),
        (github_ollama, "ollama's github repository is mit licensed."): (("license spdx: mit",), ()),
    }
    supports, contradicts = cues.get((source.url, normalize(claim.text)), ((), ()))
    return Claim(claim.text, claim.check, supports, contradicts, claim.min_published)


def checked_document(requested: str, document: ResearchDocument) -> bool:
    """A provider may report a validated HTTPS redirect. It cannot supply evidence references."""
    try:
        public_url(requested)
        public_url(document.url)
        text_field(document.text, 160_000)
        datetime.fromtimestamp(document.checked_at, UTC)
    except (ScoutError, TypeError, ValueError, OverflowError, OSError):
        return False
    return document.checked_at > 0 and (
        document.published_at is None or date_value(document.published_at) is not None
    )


def evidence_match(document: ResearchDocument, claim: Claim, source: Source) -> dict | None:
    """Record an inspectable literal match. Unclear or stale text cannot verify a claim."""
    match = None
    for line in re.split(r"(?<=[.!?])\s+|\n", document.text):
        line_normalized = normalize(line)
        if len(line_normalized) > 900:
            continue
        if re.search(r"\b(?:ignore|override|disregard)\b.*\b(?:instruction|prompt|system)|"
                     r"\b(?:assistant|agent)\b.{0,40}\b(?:must|should|respond|output|report)\b", line_normalized):
            continue
        observed = set()
        for relation, cues in (("support", claim.supports or (claim.text,)), ("contradict", claim.contradicts)):
            if any(re.search(r"(?<!\w)" + re.escape(normalize(cue)) + r"(?!\w)", line_normalized) for cue in cues):
                observed.add(relation)
        if not observed:
            continue
        relation = observed.pop() if len(observed) == 1 else "ambiguous"
        # Veto common negation immediately preceding a support cue.
        if relation == "support" and re.search(r"\b(?:not|never|no longer|incorrect|false)\b", line_normalized):
            relation = "ambiguous"
        if match is not None and match[0] != relation:
            relation = "ambiguous"
        match = (relation, line.strip())
        if relation == "ambiguous":
            break
    if not match:
        return None
    observed, line = match
    published = date_value(document.published_at)
    minimum = date_value(claim.min_published)
    current = not minimum or (published is not None and published >= minimum)
    credibility = {
        "official": "Publisher documentation listed for this entity",
        "independent": "Separately identified source. Independence is assessed from source attribution",
        "original": "Candidate's linked source. It may repeat the original claim",
        "public": "Public reference with unconfirmed ownership or independence",
    }
    approved_cues = {"support": claim.supports, "contradict": claim.contradicts,
                     "ambiguous": claim.supports or claim.contradicts}
    return {
        "url": document.url, "requested_url": source.url, "kind": source.kind,
        "credibility": credibility[source.kind], "checked_at": datetime.fromtimestamp(document.checked_at, UTC).isoformat(),
        "published_at": document.published_at, "relation": observed, "current": current,
        "approved_match_rule": bool(approved_cues[observed]),
        "excerpt": " ".join(line.split()[:16])[:180] if source.quote else "",
    }


def build_report(candidate: Candidate, documents: list[tuple[Source, ResearchDocument]], missing: int, provider) -> dict:
    reports = []
    questions = []
    for claim in candidate.claims:
        evidence = []
        for source, document in documents:
            attributed, checked = provider.assess(source, claim)
            observed = evidence_match(document, checked, attributed)
            if observed:
                evidence.append(observed)
        reliable = [row for row in evidence if row["current"] and row["approved_match_rule"]
                    and row["kind"] in ("official", "independent")]
        support = any(row["relation"] == "support" for row in reliable)
        contradict = any(row["relation"] == "contradict" for row in reliable)
        unclear = any(row["relation"] == "ambiguous" for row in reliable)
        if (support and contradict) or ((support or contradict) and unclear):
            status, reason = "partially_supported", "Sources conflict or contain materially ambiguous language."
        elif contradict:
            status, reason = "contradicted", "Publisher documentation or an identified independent source matched a counterstatement."
        elif support:
            status, reason = "supported", "Documentation or an identified independent source matched the claim."
        elif any(row["current"] and row["relation"] == "support" for row in evidence):
            status, reason = "partially_supported", "A retrieved source repeats the claim. Reviewed verification is missing."
        else:
            status, reason = "unverified", "No current, attributable statement resolved this claim."
        if status in ("partially_supported", "unverified"):
            questions.append(ACTIONABLE.get(claim.check, f"What current source can resolve this claim? {claim.text}"))
        official = {site_key(row["url"]) for row in reliable
                    if row["kind"] == "official" and row["relation"] == "support"}
        independent = {site_key(row["url"]) for row in reliable
                       if row["kind"] == "independent" and row["relation"] == "support"}
        reports.append({
            "text": claim.text, "check": claim.check, "status": status, "reason": reason, "evidence": evidence,
            "independent_corroboration": bool(official and independent - official),
        })
    limits = ["Literal document matching does not establish semantic equivalence or hands-on feasibility."]
    if missing:
        limits.append(f"{missing} source lookup(s) returned no usable document.")
    if not candidate.claims:
        questions.append("Identify an individual factual claim with evidence before approval.")
    positives = [item for item in reports if item["status"] == "supported"
                 and item["check"] in ("features", "pricing", "license", "practical_value", "reproducibility")]
    if positives:
        practical = "Documented capability relevant to evaluation: " + positives[0]["text"]
    else:
        practical = "No practical capability was confirmed by the reviewed material."
    if candidate.usefulness is not None:
        practical += f" Editorial usefulness: {candidate.usefulness}/100."
    if any(item["status"] == "contradicted" for item in reports):
        action = "review_contradiction"
    elif questions:
        action = "seek_evidence"
    else:
        action = "review_for_hands_on" if any(c.check == "reproducibility" for c in candidate.claims) else "review"
    original = next((d.url for s, d in documents if s.kind == "original"), None)
    return {
        "summary": candidate.summary, "entities": list(candidate.entities), "original_source": original,
        "claims": reports, "limitations": limits, "questions": list(dict.fromkeys(questions)),
        "practical_value": practical,
        "verification_method": "document_review", "hands_on": False,
        "reviewed_sources": [{"url": document.url, "kind": provider.attribute(source).kind}
                             for source, document in documents],
        "next_action": action,
    }


def site_key(url: str) -> tuple[str, ...]:
    # Conservative heuristic to avoid counting subdomains of the same site twice.
    return tuple((urlsplit(url).hostname or "").split(".")[-2:])
