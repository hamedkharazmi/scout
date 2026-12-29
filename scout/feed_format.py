"""Bounded RSS/Atom parsing. Feed markup never triggers network access."""

from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree
from xml.parsers import expat

from .local import ScoutError
from .public_research import FetchError, _TextParser, _clean
from .research_progress import reviewable_url

MAX_FEED_BYTES = 650_000
MAX_FEED_ITEMS = 200
MAX_REVIEWED_FEED_BYTES = 2_000_000
MAX_REVIEWED_FEED_ITEMS = 2_000


@dataclass(frozen=True)
class FeedEntry:
    key: str
    url: str
    title: str
    summary: str
    published_at: float | None
    source_urls: tuple[str, ...] = ()


def timestamp(value):
    if not value:
        return None
    try:
        try:
            date = datetime.fromisoformat(value.strip())
        except ValueError:
            date = parsedate_to_datetime(value)
        return (date if date.tzinfo else date.replace(tzinfo=UTC)).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def canonical_url(value, base=None):
    if not isinstance(value, str) or not value or len(value) > 1024 or any(ord(ch) < 33 or ord(ch) == 127 for ch in value):
        raise ScoutError("Use an exact public HTTPS feed URL.")
    try:
        parsed = urlsplit(urljoin(base, value) if base else value)
        if parsed.query or parsed.username or parsed.password or parsed.port is not None or (not base and parsed.fragment):
            raise ValueError
        path = unquote(parsed.path, errors="strict")
        if any(segment in (".", "..") for segment in path.split("/")) or any(value in parsed.path.lower() for value in ("%2f", "%25")):
            raise ValueError
        return reviewable_url(urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path or "/", "", "")))
    except (ScoutError, ValueError):
        raise ScoutError("Use an exact public HTTPS URL without credentials, query or fragment.") from None


def plain(text, limit):
    parser = _TextParser()
    parser.feed(text)
    parser.close()
    return _clean(" ".join(parser.parts))[:limit].replace("\x00", "")


def parse_feed(body, feed_url, *, max_bytes=MAX_FEED_BYTES, max_items=MAX_FEED_ITEMS):
    if (type(max_bytes) is not int or not MAX_FEED_BYTES <= max_bytes <= MAX_REVIEWED_FEED_BYTES
            or type(max_items) is not int or not MAX_FEED_ITEMS <= max_items <= MAX_REVIEWED_FEED_ITEMS):
        raise FetchError("invalid_feed_limits")
    if len(body) > max_bytes:
        raise FetchError("too_large")
    parser = expat.ParserCreate()
    depth = nodes = 0

    def reject(*_):
        raise FetchError("unsafe_xml")

    def opening(*_):
        nonlocal depth, nodes
        depth, nodes = depth + 1, nodes + 1
        if depth > 48 or nodes > 20_000:
            reject()

    def closing(*_):
        nonlocal depth
        depth -= 1

    parser.StartDoctypeDeclHandler = parser.ExternalEntityRefHandler = reject
    parser.StartElementHandler, parser.EndElementHandler = opening, closing
    try:
        parser.Parse(body, True)
        root = ElementTree.fromstring(body)
    except (expat.ExpatError, ElementTree.ParseError, LookupError, ValueError):
        raise FetchError("invalid_feed") from None
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    atom = root.tag == "feed"
    if atom:
        rows = root.findall("entry")
    elif root.tag in {"rss", "RDF"}:
        rows = root.findall("channel/item") or root.findall("item")
    else:
        raise FetchError("invalid_feed")
    if len(rows) > max_items:
        raise FetchError("too_many_items")

    result = []
    for item in rows:
        def field(*names):
            for name in names:
                node = item.find(name)
                if node is not None:
                    return " ".join(node.itertext()).strip()
            return ""

        link = next((node.get("href") or node.text for node in item.findall("link")
                     if node.get("rel", "alternate") == "alternate" and (node.get("href") or node.text)), None)
        title = plain(field("title"), 120)
        if not link or not title:
            continue
        try:
            url = canonical_url(link.strip(), feed_url)
        except ScoutError:
            continue
        key = field("id", "guid") or url
        if len(key) > 512:
            key = url
        summary = plain(field("summary", "description"), 1400)
        if atom and not summary:
            summary = plain(field("description"), 1400)
            content = item.find("content")
            if not summary and content is not None and "src" not in content.attrib and content.get("type", "text") in (
                "text", "html", "xhtml", "text/plain", "text/html", "application/xhtml+xml",
            ):
                # Escaped HTML is text. Inline XHTML needs its tags for the sanitizer.
                markup = (content.text or "") + "".join(ElementTree.tostring(child, encoding="unicode") for child in content)
                summary = plain(markup, 1400)
        result.append(FeedEntry(key, url, title, summary,
                                timestamp(field("published", "pubDate", "updated", "date"))))
    return result
