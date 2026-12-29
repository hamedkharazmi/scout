"""Convert owner-supplied X Premium content analytics CSV into scout-x-v1."""

import csv
import re
from datetime import UTC, datetime
from pathlib import Path

from .local import ScoutError
from .memory_content import ACCOUNT, categories_for

URL_ONLY = re.compile(r"^(?:https?://)?[\w.-]+\.[a-z]{2,}(?:/\S*)?$", re.I)
LINK_COMMENT = re.compile(
    r"لینک.*کامنت|گذاشتم.*کامنت|first comment|لینکشو گذاشتم|لینک توی کامنت", re.I
)
CONTENT_SIGNAL = re.compile(
    r"[🤯😳💀👀🔥🚨⚡👇🎁✅❌⭐🔗📌💡]|•|\n-|"
    r"رایگان|هوش مصنوعی|مدل|ابزار|سایت|سرور|VPS|AI|API|Claude|DeepSeek|Kimi|Qwen|GLM|"
    r"Google|Grok|ChatGPT|OpenAI|GitHub|Devin|Higgsfield|Seedance|Kling|Ollama",
    re.I,
)
KNOWN_ENTITIES = (
    "DeepSeek", "Kimi", "Qwen", "GLM", "Claude", "Claude Code", "Claude Max",
    "Gemini", "Google AI Pro", "Grok", "ChatGPT", "OpenAI", "Anthropic",
    "Devin", "Cognition", "Higgsfield", "Seedance", "Kling", "Nano Banana",
    "Ollama", "Perplexity", "Replit", "Cursor", "ComfyUI", "Whisper", "Venice",
)
ENTITY_PATTERNS = tuple((name, re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", re.I)) for name in KNOWN_ENTITIES)
DOMAIN = re.compile(r"(?<![@\w/])([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:com|ai|dev|io|org|net|sh|app|tech|ac|me|co|pages\.dev|vercel\.app))(?:/[^\s…)]*)?", re.I)


def _int_field(row: dict, *names: str) -> int:
    for name in names:
        raw = row.get(name)
        if raw not in (None, ""):
            try:
                value = int(float(str(raw).replace(",", "").strip()))
                if value >= 0:
                    return value
            except ValueError:
                pass
    return 0


def _parse_date(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise ScoutError("X analytics CSV row is missing a publication date.")
    for fmt in ("%a, %b %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, fmt).replace(hour=12, tzinfo=UTC)
            return dt.isoformat(timespec="seconds")
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat(timespec="seconds")
    except ValueError as error:
        raise ScoutError(f"Unsupported X analytics date format: {text!r}") from error


def is_main_post(text: str, *, likes: int = 0, bookmarks: int = 0) -> bool:
    clean = (text or "").strip()
    if not clean or clean.startswith("@"):
        return False
    if URL_ONLY.fullmatch(clean):
        return False
    if len(clean) < 75 and LINK_COMMENT.search(clean):
        return False
    if len(clean) < 60 and likes < 15 and not CONTENT_SIGNAL.search(clean):
        return False
    if (
        likes <= 3
        and bookmarks <= 3
        and len(clean) < 190
        and not re.search(r"[🤯😳💀🔥🚨⚡👇🎁📌]|•|\n-", clean)
    ):
        return False
    return True


def _extract_entities(text: str) -> list[str]:
    return [name for name, pattern in ENTITY_PATTERNS if pattern.search(text)][:12]


def _extract_links(text: str) -> list[str]:
    found = []
    for match in DOMAIN.finditer(text):
        candidate = match.group(0).rstrip(".,);!?…")
        if "…" in candidate or candidate.lower().startswith(("x.com/", "twitter.com/", "t.co/")):
            continue
        url = candidate if candidate.lower().startswith(("http://", "https://")) else "https://" + candidate
        if url not in found:
            found.append(url)
    return found[:12]


def load_x_analytics_csv(
    path: Path,
    *,
    account: str = ACCOUNT,
    collected_at: str | None = None,
    include_replies: bool = False,
) -> dict:
    """Convert an owner-supplied X Premium content analytics CSV into scout-x-v1."""
    if not path.is_file():
        raise ScoutError(f"CSV file not found: {path}")
    if path.stat().st_size > 32_000_000:
        raise ScoutError("CSV file exceeds the 32 MB import limit.")
    stamp = collected_at or datetime.now(UTC).isoformat(timespec="seconds")
    posts = []
    seen = set()
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or not ({"Post id", "Post text"} <= set(reader.fieldnames)):
            raise ScoutError("Expected an X Premium content analytics CSV with 'Post id' and 'Post text' columns.")
        for row in reader:
            identifier = (row.get("Post id") or "").strip()
            text = (row.get("Post text") or "").strip()
            if not identifier or not text or identifier in seen:
                continue
            likes = _int_field(row, "Likes")
            bookmarks = _int_field(row, "Bookmarks")
            if not include_replies and not is_main_post(text, likes=likes, bookmarks=bookmarks):
                continue
            seen.add(identifier)
            metrics = {
                "views": _int_field(row, "Impressions"),
                "likes": likes,
                "bookmarks": bookmarks,
                "reposts": _int_field(row, "Reposts"),
                "replies": _int_field(row, "Replies"),
            }
            entry = {
                "id": identifier,
                "text": text,
                "published_at": _parse_date(row.get("Date", "")),
                "categories": categories_for(text),
                "entities": _extract_entities(text),
                "links": _extract_links(text),
                "metrics": metrics,
            }
            posts.append(entry)
    if not posts:
        raise ScoutError("No eligible posts were found in the X analytics CSV.")
    return {
        "format": "scout-x-v1",
        "account": "@" + account.lstrip("@"),
        "collected_at": stamp,
        "posts": posts,
    }
